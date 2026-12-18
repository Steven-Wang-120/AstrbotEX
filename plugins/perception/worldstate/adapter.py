"""Read-only D04 projection through the existing EX ObservationStore.

This instance is private to the plugin. It neither configures the running
DecisionService's store nor publishes to TopicBus. A composition layer can call
it after explicitly enabling the plugin; it is not a motion admission bypass.
"""
from __future__ import annotations

import hashlib
import threading

from astrbot_ex.core.decision.observations import ObservationStore
from .schema import JOINT_PORTS, plain

VISION_SOURCE = 'jetmax.camera.front'
JOINT_SOURCE = 'jetmax.joints'
SOURCES = (VISION_SOURCE, JOINT_SOURCE)


class D04Adapter:
    def __init__(self, store):
        self.world = store
        self._lock = threading.RLock()
        self._store = None
        self._session = None
        self._signatures = {}
        self._seq = {sid: 0 for sid in SOURCES}
        self._closed = False

    def _configure(self, session):
        if self._store is not None:
            self._store.close()
        self._store = ObservationStore(clock_ns=self.world.clock_ns,
                                       wall_clock=self.world.wall_clock)
        # Topics are declaration identities, not publications or ROS endpoints.
        self._store.configure([dict(owner='worldstate', generation=session,
            enabled=True, available=True, guide={'content_hash': 'd04-world-state-v1'},
            manifest={'observation_sources': {
                VISION_SOURCE: {'topic': 'world_state.camera', 'max_age_ms': 10000,
                                'required_fields': ['stream_id', 'frame_id', 'objects']},
                JOINT_SOURCE: {'topic': 'world_state.joints', 'max_age_ms': 500,
                               'required_fields': ['stream_id', 'joints']}}})])
        self._session, self._signatures = session, {}
        self._seq = {sid: 0 for sid in SOURCES}

    def _put(self, sid, signature, data, epoch, age, error=''):
        if self._signatures.get(sid) == signature:
            return
        self._seq[sid] += 1
        # Receipt-based ages are lower bounds, not hardware sampling ages.
        # Encode the existing EX source-time input from local elapsed time only.
        timestamp = self.world.wall_clock() - age / 1000 if not error else None
        if error:
            data['world_state_error'] = error
        try:
            self._store.ingest(sid, data, source_epoch=epoch, seq=self._seq[sid],
                               source_timestamp=timestamp)
        except (ValueError, TypeError, OverflowError) as exc:
            # Replace the old valid envelope with an explicit failed sample.
            self._store.ingest(sid, {'world_state_error': 'projection_failed:' + type(exc).__name__},
                               source_epoch=epoch, seq=self._seq[sid], source_timestamp=None)
        self._signatures[sid] = signature

    def snapshot(self, *, captured=None):
        with self._lock:
            if self._closed:
                return []
            captured = self.world.capture() if captured is None else captured
            if captured['session'] != self._session:
                self._configure(captured['session'])
            now = captured['now_ns']
            slot = captured['slots']['yolo_json']
            if slot['seq']:
                raw = slot['data']
                epoch = slot['epoch'] or captured['session']
                data = plain(raw) if raw else dict(stream_id='', frame_id='', objects=[])
                error = slot['error'] or (('upstream_status:' + raw['status'])
                                         if raw and raw['status'] != 'ok' else '')
                data.update(source_epoch=epoch,
                            timing={'source_kind': 'ros_receive',
                                    'sensor_timestamp_available': False,
                                    'age_excludes_transport_and_inference': True,
                                    'ros_publisher_identity_available': bool(slot['publisher_id']),
                                    'worker_restart_detectable': bool(raw and raw.get('upstream_epoch'))},
                            image=captured['image'])
                for obj in data['objects']:
                    obj['track_session'] = 'det:' + epoch
                age = max(0, now - slot['received_ns']) / 1e6
                self._put(VISION_SOURCE, (epoch, slot['seq']), data, epoch, age, error)
            joint_slots = [captured['slots'][p] for p in JOINT_PORTS]
            if any(s['seq'] for s in joint_slots):
                epochs = '|'.join(s['epoch'] for s in joint_slots)
                epoch = 'joints-' + hashlib.sha256((captured['session'] + epochs).encode()).hexdigest()[:24]
                signature = tuple((s['epoch'], s['seq']) for s in joint_slots)
                missing = [JOINT_PORTS[p] for p in JOINT_PORTS if captured['slots'][p]['data'] is None]
                ages = [max(0, now - s['received_ns']) / 1e6 for s in joint_slots if s['data'] is not None]
                ages.extend(j['receipt_age_ms'] for name, j in captured['joints'].items()
                            if name != 'gripper' and j.get('receipt_age_ms') is not None)
                data = dict(source_epoch=epoch, stream_id='arm', sensor_timestamp_available=False,
                            joints=captured['joints'], missing_joints=missing,
                            gripper={'last_written_deg': captured['joints']['gripper']['last_written_deg']})
                self._put(JOINT_SOURCE, signature, data, epoch, max(ages, default=0),
                          'missing_joint_sources' if missing else '')
            return self._store.snapshot(SOURCES)

    def validate_target(self, target_ref):
        """Existing five-field target validation, no command submission."""
        with self._lock:
            self.snapshot()
            if self._closed or self._store is None:
                return [], 'observation_missing'
            return self._store.relevant({'requires_observations': [VISION_SOURCE]},
                                        {'target_ref': target_ref}, dangerous=True)

    def jpeg_for_observation(self, observation_id):
        """Never silently substitute today's latest frame for a frozen reference."""
        with self._lock:
            observations = self.snapshot()
            matches = [o for o in observations if o['source_id'] == VISION_SOURCE
                       and o['observation_id'] == observation_id and o['health']['status'] == 'ok']
            if len(matches) != 1:
                return None
            image = matches[0]['data']['image']
            if not image['available']:
                return None
            return self.world.jpeg_for(image['stream_id'], image['frame_id'])

    def close(self):
        with self._lock:
            self._closed = True
            if self._store is not None:
                self._store.close()
