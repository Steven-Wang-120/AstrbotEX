"""EX entry point for the isolated, read-only world-state plugin."""
from __future__ import annotations

import copy
from concurrent.futures import wait
from astrbot_ex.core.latest import LatestWorker
import json
from pathlib import Path

from .adapter import D04Adapter
from .camera_sources import CAMERAS
from .recording import Recorder
from .schema import JOINT_PORTS, PORTS, plain
from .store import WorldStateStore


class Plugin:
    id = 'worldstate'

    def __init__(self, context):
        self.context = context
        config = getattr(context, 'config', None) or {}
        self.store = WorldStateStore(sensor_origin=config.get('sensor_origin', 'unknown'),
                                     use_sim_time=config.get('use_sim_time', False),
                                     pairing_window_ms=config.get('pairing_window_ms', 100),
                                     source_clock_domains=config.get('source_clock_domains'))
        self.adapter = D04Adapter(self.store)
        self._handles = {}
        self._lanes = {port: LatestWorker("sensor-" + port) for port in PORTS}
        self._jobs = {}
        self._generation = 0
        self._active = False
        self._started_ns = 0
        self._published_version = None
        self._next_health_ns = 0
        self._sequences = {'worldstate.snapshot': 0, 'worldstate.health': 0}
        self._publish_error = ''
        self._publish_errors = {}
        self._recorder = Recorder(getattr(context, 'plugin_root', Path(__file__).resolve().parent),
            (getattr(context, 'config', None) or {}).get('acceptance_recording', False))

    def _enabled(self, topic):
        config = getattr(self.context, 'config', None) or {}
        ps = config.get('pubsub', {})
        return bool(ps.get('publish_enabled', False) and topic in ps.get('enabled_topics', []))

    def _send(self, topic, payload, *, ttl_ms=None):
        if not self._enabled(topic):
            return False
        try:
            # TopicBus retains references. Never give it the store's objects.
            detached = plain(payload)
            detached['source_epoch'] = payload['session']
            encoded = json.dumps(detached, allow_nan=False, ensure_ascii=False)
            if len(encoded.encode('utf-8')) > 262144:
                raise ValueError('worldstate_payload_exceeds_256_KiB')
            seq = self._sequences[topic] + 1
            self.context.topic_bus.publish_payload(topic, timestamp=self.store.wall_clock(),
                source=self.id, seq=seq, ttl_ms=ttl_ms, payload=copy.deepcopy(detached))
            self._sequences[topic] = seq
            self._publish_errors.pop(topic, None)
            self._publish_error = '; '.join(self._publish_errors.values())
            return True
        except Exception as exc:
            self._publish_errors[topic] = topic + ':' + type(exc).__name__ + ':' + str(exc)[:192]
            self._publish_error = '; '.join(self._publish_errors.values())
            return False

    @staticmethod
    def _field_clocks(snapshot):
        """Expose independent clocks so a joint update cannot refresh a camera."""
        if not snapshot:
            return {}
        ports = {"objects": "yolo_json", "image": "yolo_jpg", "chassis": "odom",
                 "navigation.slam_tracking_ok": "slam_tracking", "navigation.nav2_active": "nav2_active"}
        for name, (raw, detections, marked) in CAMERAS.items():
            ports.update({f"cameras.{name}": detections, f"cameras.{name}.raw": raw,
                          f"cameras.{name}.annotated": marked})
        ports.update({"joints." + name: port for port, name in JOINT_PORTS.items()})
        clocks = {}
        for field, port in ports.items():
            health = snapshot["sources"][port]
            received = health["received_monotonic_ns"]
            sampled = received
            if received and health.get("source_age_ms") is not None:
                sampled = min(received, snapshot["generated_monotonic_ns"] - int(health["source_age_ms"] * 1e6))
            clocks["snapshot." + field] = [sampled, health.get("fresh_limit_ms"), health["status"]]
            if port in JOINT_PORTS and port != "joint_gripper":
                joint = snapshot["joints"][JOINT_PORTS[port]]
                lag = joint.get("receipt_age_ms")
                ok = joint.get("feedback_valid") and type(lag) in (int, float) and lag >= 0
                clocks["snapshot." + field + ".position_raw"] = [
                    snapshot["generated_monotonic_ns"] - int(lag * 1e6) if ok else None,
                    200, health["status"] if ok else "feedback_invalid"]
        return clocks

    def _publish(self, *, force_health=False):
        version = self.store.version
        if self._enabled('worldstate.snapshot') and version != self._published_version:
            captured = self.store.capture()
            # Freeze source-specific D04 identities from this same capture.
            # Controllers still call observations(), never the TopicBus payload.
            self.adapter.snapshot(captured=captured)
            payload = dict(schema='worldstate.snapshot.v1', session=captured['session'],
                revision=captured['revision'], active=self._active, snapshot=captured['snapshot'],
                field_clocks=self._field_clocks(captured['snapshot']))
            if self._send('worldstate.snapshot', payload):
                self._published_version = (captured['session'], captured['revision'])
                self._recorder.write(dict(event='d04_capture', monotonic_ns=captured['now_ns'],
                    session=captured['session'], revision=captured['revision'],
                    snapshot_seq=self._sequences['worldstate.snapshot'],
                    observations=self.observations(), snapshot=plain(captured['snapshot'])))
        now = self.store.clock_ns()
        if force_health or now >= self._next_health_ns:
            payload = dict(schema='worldstate.health.v1', session=self.store.session,
                           active=self._active, snapshot_revision=self.store.version[1],
                           sources=self.store.sources())
            if self._send('worldstate.health', payload, ttl_ms=1000):
                # Keep the original cadence despite Actor tick jitter. Emit at
                # most once per step; skip missed deadlines instead of bursts.
                period = 100_000_000
                if not self._next_health_ns:
                    self._next_health_ns = now + period
                else:
                    self._next_health_ns += max(1, (now - self._next_health_ns) // period + 1) * period

    def get_status(self):
        return dict(active=self._active, session=self.store.session,
                    publication_sequences=dict(self._sequences),
                    publication_error=self._publish_error,
                    publication_errors=dict(self._publish_errors), sources=plain(self.sources()))

    def on_load(self):
        for port in PORTS:
            try:
                self._handles[port] = self.context.ros.subscribe(port)
            except Exception as exc:
                self.store.fail(port, 'subscribe_failed:' + type(exc).__name__)

    def on_runtime_start(self):
        self._generation += 1
        self.store.reset()
        self._started_ns = self.store.clock_ns()
        self._active = True
        self._published_version = None
        self._next_health_ns = 0

    @staticmethod
    def _read(handle):
        status = handle.status()
        if not status.get('resource_created') or status.get('state') in ('error', 'closed', 'disabled'):
            return status, None
        return status, handle.take_latest()

    def on_worker_step(self):
        if not self._active:
            return
        started = []
        for port, handle in self._handles.items():
            if port not in self._jobs:
                job = self._lanes[port].submit(port, self._read, handle)
                self._jobs[port] = self._generation, job
                started.append(job)
        if started:
            wait(started, timeout=.005)
        # Only the actor mutates the store. Process simulation clock rewinds first.
        for port in ('clock', *(p for p in PORTS if p != 'clock')):
            pair = self._jobs.get(port)
            if not pair:
                self.store.fail(port, 'subscription_unavailable')
                continue
            generation, job = pair
            if not job.done():
                continue
            del self._jobs[port]
            if generation != self._generation:
                continue
            try:
                status, item = job.result()
                self.store.transport(port, status)
                if item is not None and item.received_monotonic_ns >= self._started_ns:
                    self.store.ingest(port, item)
            except Exception as exc:
                self.store.fail(port, 'subscription_failed:' + type(exc).__name__)
        self._publish()

    def on_runtime_stop(self, reason='runtime_stop'):
        self._active = False
        self._generation += 1
        self.store.reset()
        self._publish(force_health=True)

    def on_environment_deactivating(self, *args, **kwargs):
        # Binding generation checks will accept only new data when it returns.
        self._generation += 1
        self.store.reset()
        self._started_ns = self.store.clock_ns()

    def on_unload(self):
        self.on_runtime_stop('unload')
        self.adapter.close()
        closing = [self._lanes[p].submit(p, handle.close) for p, handle in self._handles.items()]
        if closing:
            wait(closing, timeout=.05)
        self._jobs.clear()
        self._handles.clear()
        self._recorder.close()

    def snapshot(self):
        return self.store.snapshot()

    def sources(self):
        return self.store.sources()

    def raw_frame(self):
        return self.store.raw_frame() if self._active else None

    def latest_jpeg(self):
        return self.store.latest_jpeg()

    def capture_observation(self):
        return self.store.capture_observation()

    def read_view_source(self, output):
        """Return one camera sample without refreshing the sensor's age."""
        if output not in CAMERAS:
            raise ValueError("unknown_camera")
        capture = self.capture_observation()
        camera = (capture.get("snapshot") or {}).get("cameras", {}).get(output, {})
        data = camera.get("raw") or {}
        received = capture["received_monotonic_ns"].get(camera.get("raw_port"))
        if not data.get("available") or not received:
            raise ValueError(data.get("reason") or "frame_missing")
        frame = data.get("frame_id")
        if frame is None:
            frame = data.get("source_stamp_ns") or received
        return dict(data=data, received_ns=received, frame=frame,
                    source_epoch=data["source_epoch"], image=capture["images"].get(output))

    def observations(self):
        return self.adapter.snapshot()

    def validate_target(self, target_ref):
        return self.adapter.validate_target(target_ref)

    def jpeg_for_observation(self, observation_id):
        return self.adapter.jpeg_for_observation(observation_id)
