"""One latest slot per source; diagnostics do not authorize motion."""
from __future__ import annotations

import copy
import hashlib
import json
import threading
import time
import uuid
from dataclasses import dataclass, field

from .schema import (PORTS, JOINT_PORTS, HEALTH_LIMITS_MS, freeze, plain,
                     finite, get, stamp_ns, parse_detection, parse_image, parse_joint, parse_auxiliary)
from .camera_sources import CAMERAS, RAW, DETECTIONS, ANNOTATED, camera_summary


@dataclass
class _Slot:
    data: dict | None = None
    jpeg: bytes | None = None
    received_ns: int = 0
    stamp_ms: float | None = None
    seq: int = 0
    epoch: str = ''
    epoch_started_ns: int = 0
    identity: tuple | None = None
    error: str = ''
    transport_state: str = 'not_observed'
    transport_binding: tuple | None = None
    receipt_anchor_ns: int | None = None
    last_source_stamp_ns: int | None = None
    last_raw_position: int | None = None
    feedback_seq: int = 0
    frame_counter: int = -1
    jpeg_hash: str = ''
    frame_digest: str = ''
    retired: set = field(default_factory=set)


class WorldStateStore:
    def __init__(self, *, clock_ns=time.monotonic_ns, wall_clock=time.time,
                 sensor_origin='unknown', use_sim_time=False, pairing_window_ms=100, source_clock_domains=None):
        if sensor_origin not in ('real', 'fake', 'sim_isaac', 'unknown'):
            raise ValueError('invalid_sensor_origin')
        if type(use_sim_time) is not bool or ((sensor_origin == 'sim_isaac') != use_sim_time):
            raise ValueError('sim_isaac_requires_sim_clock')
        if not finite(pairing_window_ms) or not 0 < pairing_window_ms <= 1000:
            raise ValueError('invalid_pairing_window')
        self.sensor_origin, self.use_sim_time = sensor_origin, use_sim_time
        self.pairing_window_ms = pairing_window_ms
        # The existing camera bindings use the Nano host ROS clock. Odometry can
        # come from a different clock and needs a confirmed binding for wall age.
        stamped = RAW | ANNOTATED | {'odom'}
        self.stamp_domains = {p: 'ros_sim' if use_sim_time else 'host_wall' if p in RAW else 'source_only'
                              for p in stamped}
        if source_clock_domains is not None:
            allowed = {'ros_sim'} if use_sim_time else {'host_wall', 'source_only'}
            if (not isinstance(source_clock_domains, dict) or
                    any(k not in stamped or v not in allowed for k, v in source_clock_domains.items())):
                raise ValueError('invalid_source_clock_domains')
            self.stamp_domains.update(source_clock_domains)
        self.clock_ns, self.wall_clock = clock_ns, wall_clock
        self._lock = threading.RLock()
        self.reset()

    def reset(self):
        with self._lock:
            self.session = 'world-' + uuid.uuid4().hex
            self._revision = 0
            self._generation = None
            self._session_start_ns = 0
            self._slots = {name: _Slot() for name in PORTS}

    @property
    def version(self):
        with self._lock:
            return (self.session, self._revision)

    def _clear(self, slot, reason):
        slot.data, slot.jpeg = None, None
        slot.error = reason
        slot.seq += 1
        self._revision += 1

    def fail(self, source, reason):
        with self._lock:
            slot = self._slots[source]
            reason = str(reason)[:192]
            if slot.data is not None or slot.error != reason:
                self._clear(slot, reason)

    def transport(self, source, status):
        """A removed/rebound subscription cannot lend its old data to a new source."""
        with self._lock:
            slot = self._slots[source]
            binding = (status.get('environment_generation'), status.get('binding_generation'))
            state = str(status.get('state', 'unknown'))
            if slot.transport_binding is not None and binding != slot.transport_binding:
                self._clear(slot, 'binding_changed')
            slot.transport_binding, slot.transport_state = binding, state
            if not status.get('resource_created', False):
                self.fail(source, 'transport_' + state)
            elif state in ('error', 'closed', 'disabled'):
                self.fail(source, 'transport_' + str(status.get('reason_code') or state))

    def ingest(self, source, item):
        if source not in PORTS:
            raise ValueError('unknown_source')
        received = get(item, 'received_monotonic_ns')
        now = self.clock_ns()
        if type(received) is not int or not 0 <= received <= now:
            self.fail(source, 'invalid_receive_time')
            return False
        try:
            message, jpeg = get(item, 'message'), None
            if source in DETECTIONS:
                data = parse_detection(message, DETECTIONS[source])
            elif source in JOINT_PORTS:
                data = parse_joint(message, JOINT_PORTS[source])
            elif source in RAW or source in ANNOTATED:
                data, jpeg = parse_image(message)
            else:
                data = parse_auxiliary(source, message)
        except (ValueError, TypeError, OverflowError, RecursionError, UnicodeError) as exc:
            self.fail(source, type(exc).__name__ + ':' + str(exc)[:140])
            return False
        publisher = get(item, 'source_id')
        if publisher is not None and (not isinstance(publisher, str) or len(publisher) > 512):
            self.fail(source, 'invalid_publisher_identity')
            return False
        if any(type(get(item, key, 0)) is not int or get(item, key, 0) < 0
               for key in ('generation', 'binding_generation')):
            self.fail(source, 'invalid_binding_generation')
            return False
        identity = (get(item, 'generation', 0), get(item, 'binding_generation', 0),
                    get(item, 'source_id'), data.get('stream_id'),
                    data.get('upstream_epoch') or data.get('session_id'))
        with self._lock:
            if self._generation is not None and identity[0] < self._generation:
                return False
            if received < self._session_start_ns:
                return False
            if self._generation is not None and identity[0] > self._generation:
                self.reset()
            self._generation = identity[0]
            slot = self._slots[source]
            # An in-flight old binding must not overwrite the current binding.
            if slot.transport_binding is not None and identity[:2] != slot.transport_binding:
                return False
            if source == 'clock' and self.use_sim_time and slot.data and received >= slot.received_ns and (
                    data['sim_time_ns'] < slot.data['sim_time_ns']):
                self.reset()
                self._generation, self._session_start_ns = identity[0], received
                slot = self._slots[source]
            if slot.identity and received < slot.received_ns:
                return False
            if identity in slot.retired:
                return False
            if slot.identity != identity:
                if len(slot.retired) >= 64:
                    self.fail(source, 'publisher_identity_capacity')
                    return False
                if slot.identity is not None:
                    slot.retired.add(slot.identity)
                self._clear(slot, '')
                slot.epoch = 'src-' + uuid.uuid4().hex
                slot.epoch_started_ns = received
                slot.identity = identity
                slot.feedback_seq = 0
                slot.receipt_anchor_ns = slot.last_source_stamp_ns = slot.last_raw_position = None
                slot.frame_counter, slot.frame_digest = -1, ''
            # Reject duplicate/regressed headers even after an intervening parse
            # error cleared the payload. A confirmed new source starts anew.
            stamp = data.get('source_stamp_ns')
            if source in RAW or source == 'odom':
                if stamp is None or (stamp == 0 and not self.use_sim_time):
                    self.fail(source, 'missing_source_stamp')
                    return False
                if slot.last_source_stamp_ns is not None and stamp <= slot.last_source_stamp_ns:
                    return False
                if self.stamp_domains[source] == 'host_wall' and stamp > round(self.wall_clock() * 1e9) + 1000:
                    self.fail(source, 'invalid_host_wall_stamp')
                    return False
                if self.stamp_domains[source] == 'ros_sim':
                    sim_clock = self._slots['clock'].data
                    if sim_clock is None or stamp > sim_clock['sim_time_ns']:
                        self.fail(source, 'invalid_sim_time_stamp')
                        return False
                slot.last_source_stamp_ns = stamp
            counter = (data['source_frame_id'] if source in DETECTIONS else
                       int(data['frame_id'].removeprefix('front-'))
                       if source in ANNOTATED | RAW and data['frame_id'] is not None else None)
            if counter is not None:
                digest = hashlib.sha256(json.dumps(data, sort_keys=True).encode() + (jpeg or b'')).hexdigest()
                if counter <= slot.frame_counter:
                    if counter == slot.frame_counter and digest == slot.frame_digest:
                        return False
                    self.fail(source, 'non_increasing_frame')
                    return False
                slot.frame_counter, slot.frame_digest = counter, digest
            if source in JOINT_PORTS:
                if slot.data is not None and json.dumps(data, sort_keys=True) == json.dumps(slot.data, sort_keys=True):
                    return False
                stamp = stamp_ns(data['received_at'])
                age = data.get('receipt_age_ms')
                anchor = received - round(age * 1e6) if finite(age) and age >= 0 else None
                if stamp:
                    previous = slot.last_source_stamp_ns
                    if previous is not None and stamp < previous:
                        return False
                    if stamp == previous:
                        if data['position_raw'] != slot.last_raw_position:
                            self.fail(source, 'position_changed_without_new_receipt')
                            return False
                        if anchor is not None and slot.receipt_anchor_ns is not None:
                            anchor = min(anchor, slot.receipt_anchor_ns)
                            data['receipt_age_ms'] = (received - anchor) / 1e6
                    else:
                        slot.feedback_seq += 1
                        slot.receipt_anchor_ns = None
                    slot.last_source_stamp_ns, slot.last_raw_position = stamp, data['position_raw']
                    if anchor is not None:
                        slot.receipt_anchor_ns = anchor
            slot.data, slot.jpeg, slot.received_ns = data, jpeg, received
            slot.jpeg_hash = hashlib.sha256(jpeg).hexdigest() if jpeg else ''
            slot.stamp_ms = self.wall_clock() * 1000 - (now - received) / 1e6
            slot.seq += 1
            slot.error = ''
            self._revision += 1
            return True

    def _health(self, source, slot, now):
        age = (now - slot.received_ns) / 1e6 if slot.data is not None else None
        error = slot.error
        if age is not None and age < 0:
            error = 'local_clock_regressed'
        if error or slot.data is None:
            health = 'missing'
        elif source in DETECTIONS and slot.data['status'] != 'ok':
            health, error = 'missing', 'upstream_status:' + slot.data['status']
        else:
            fresh, expiry = HEALTH_LIMITS_MS[source]
            health = 'ok' if age <= fresh else 'stale' if age <= expiry else 'missing'
        source_age = None
        domain = self.stamp_domains.get(source)
        if self.use_sim_time and source != 'clock':
            clock_slot = self._slots['clock']
            if self._health('clock', clock_slot, now)['status'] != 'ok':
                health, error = 'missing', 'simulation_clock_unavailable'
            elif domain == 'ros_sim' and slot.data:
                stamp = slot.data.get('source_stamp_ns')
                if stamp is not None:
                    source_age = (clock_slot.data['sim_time_ns'] - stamp) / 1e6
        elif domain == 'host_wall' and slot.data:
            stamp = slot.data.get('source_stamp_ns')
            if stamp:
                # wall_clock() has float seconds resolution around the Unix epoch.
                source_age = (round(self.wall_clock() * 1e9) - stamp) / 1e6
                if -.001 <= source_age < 0:
                    source_age = 0.
        if health == 'ok' and domain in ('host_wall', 'ros_sim'):
            if source_age is None or source_age < 0:
                health, error = 'missing', 'invalid_' + ('sim_time' if self.use_sim_time else 'host_wall') + '_stamp'
            elif source_age > HEALTH_LIMITS_MS[source][0]:
                health = 'missing' if source_age > HEALTH_LIMITS_MS[source][1] else 'stale'
                error = 'source_stamp_stale'
        if health != 'ok' and not error:
            error = 'source_' + health
        return dict(status=health, age_ms=max(0, age) if age is not None else None,
                    fresh_limit_ms=HEALTH_LIMITS_MS[source][0],
                    error=error, seq=slot.seq, source_epoch=slot.epoch or None,
                    transport_state=slot.transport_state, source_id=source,
                    stamp_ms=slot.stamp_ms, stamp_basis='host_receive_estimate',
                    received_monotonic_ns=slot.received_ns if slot.data is not None else None,
                    sensor_origin=self._origin(source, slot),
                    source_time_domain=domain or ('ros_sim' if self.use_sim_time else 'unspecified'),
                    source_age_ms=source_age if source_age is not None and source_age >= 0 else None,
                    source_stamp_ns=(slot.data or {}).get('source_stamp_ns'),
                    source_time=(slot.data or {}).get('source_timestamp'),
                    clock_domain='host_monotonic')

    def _origin(self, source, slot):
        if source in JOINT_PORTS and slot.data:
            backend = slot.data['backend']
            return backend if backend in ('real', 'fake', 'sim_isaac') else 'unknown'
        return self.sensor_origin

    def sources(self):
        with self._lock:
            now = self.clock_ns()
            result = {p: self._health(p, s, now) for p, s in self._slots.items()}
            result['scan'] = dict(status='missing', age_ms=None, error='not_configured')
            return freeze(result)

    def _joint(self, port, slot, now):
        from .joint_normalization import normalize_joint_state
        if slot.data is None:
            return dict(joint=JOINT_PORTS[port], feedback_valid=False,
                        position_raw={'state': 'unsupported' if port == 'joint_gripper' else 'unknown',
                                      'reason': 'no_position_feedback' if port == 'joint_gripper' else 'source_missing'},
                        abi_status='missing', abi_issues=['missing_message'], sensor_origin=self.sensor_origin,
                        receipt_age_ms=None, sensor_timestamp_available=False,
                        physical_stop_confirmed=False,
                        last_written_deg={'state': 'unknown', 'reason': 'source_missing'})
        result = normalize_joint_state(slot.data, source_epoch=slot.epoch,
                                       received_monotonic_ns=slot.received_ns,
                                       now_monotonic_ns=now, max_age_ms=500)
        arm = port != 'joint_gripper'
        raw_target, angle_target = slot.data['target_raw'], slot.data['target_deg']
        has_goal = bool(slot.data['goal_id'])
        issues = list(slot.data['abi_issues'])
        result.update(measured_force_n=None, force_reason='no_force_feedback',
                      abi_status='schema_mismatch' if issues else 'fields_valid',
                      abi_issues=issues, sensor_origin=self._origin(port, slot),
                      tolerance_raw=slot.data['tolerance_raw'] if slot.data['tolerance_raw'] != -1 else None,
                      tolerance_reason='unconfigured_or_pwm' if slot.data['tolerance_raw'] == -1 else None,
                      write_started_ns=slot.data['write_started_ns'],
                      write_finished_ns=slot.data['write_finished_ns'],
                      write_clock_domain='driver_host_monotonic',
                      source_feedback_valid=slot.data['feedback_valid'] is True,
                      feedback_seq=slot.feedback_seq,
                      state_age_ms=max(0, now - slot.received_ns) / 1e6,
                      control_enabled=slot.data['control_enabled'] is True,
                      motion_configured=slot.data['motion_configured'] is True,
                      driver_error=slot.data['error'],
                      target_raw=({'state': 'command', 'value': raw_target, 'unit': 'raw'}
                                  if arm and has_goal and type(raw_target) is int else
                                  {'state': 'unknown', 'reason': 'no_applicable_goal'}),
                      target_deg=({'state': 'command', 'value': angle_target, 'unit': 'pwm_deg'}
                                  if not arm and finite(angle_target) else
                                  {'state': 'unknown', 'reason': 'no_applicable_command'}))
        return result

    def _image(self, now):
        det, image = self._slots['yolo_json'], self._slots['yolo_jpg']
        health = self._health('yolo_jpg', image, now)
        metadata = dict(available=False, match='missing', lag_frames=None,
                        frame_id=None, stream_id=None, age_ms=health['age_ms'])
        if image.data is None or image.jpeg is None or health['status'] == 'missing':
            return metadata
        metadata.update(frame_id=image.data['frame_id'], stream_id=image.data['stream_id'])
        if det.data is None or det.data['status'] != 'ok' or image.data['stream_id'] != det.data['stream_id']:
            return metadata
        # A restart/rebind invalidates old JPEGs even if upstream counters persist.
        if image.received_ns < det.epoch_started_ns:
            return metadata
        image_frame = image.data['frame_id']
        if image_frame is None:
            return metadata
        lag = det.data['source_frame_id'] - int(image_frame.removeprefix('front-'))
        if lag >= 0:
            metadata.update(available=True, match='exact' if lag == 0 else 'lagged', lag_frames=lag)
        return metadata

    def _joint_summary(self, joints, health):
        in_flight, idle, arrivals = [], [], []
        known = all(j['abi_status'] == 'fields_valid' for j in joints.values())
        sessions = {j.get('session_id') for j in joints.values()}
        if len(sessions) != 1:
            known = False
        for port, name in JOINT_PORTS.items():
            state = joints[name]
            h = health[port]
            phase = state.get('phase')
            if self.sensor_origin != 'unknown' and h['sensor_origin'] != self.sensor_origin:
                known = False
            if (name != 'gripper' and not state.get('feedback_valid')) or state.get('driver_error'):
                known = False
            if h['status'] != 'ok' or phase not in (
                    'idle', 'reserved', 'queued', 'executing', 'cancelling', 'stopping'):
                known = False
            if h['received_monotonic_ns'] is not None:
                arrivals.append(h['received_monotonic_ns'])
            idle.append(phase == 'idle')
            if (phase in ('reserved', 'queued', 'executing', 'cancelling', 'stopping') and
                    state.get('goal_id') and state['abi_status'] == 'fields_valid' and h['status'] == 'ok'):
                in_flight.append(dict(joint=name, goal_id=state['goal_id'], phase=phase,
                                      source_epoch=state['source_epoch']))
        skew = (max(arrivals) - min(arrivals)) / 1e6 if len(arrivals) == len(joints) else None
        return dict(in_flight_commands=in_flight, all_joints_idle=all(idle) if known else None,
                    max_joint_skew_ms=skew, joint_skew_basis='host_receive_monotonic',
                    stale_sources=[p for p, h in health.items() if h['status'] != 'ok'])

    def snapshot(self, *, now_ns=None):
        with self._lock:
            if not any(s.data is not None for s in self._slots.values()):
                return None
            now = self.clock_ns() if now_ns is None else now_ns
            health = {p: self._health(p, s, now) for p, s in self._slots.items()}
            cameras = {camera: camera_summary(camera, self._slots, health, self.pairing_window_ms)
                       for camera in CAMERAS}
            joints = {name: self._joint(p, self._slots[p], now) for p, name in JOINT_PORTS.items()}

            def fresh(port):
                return self._slots[port].data if health[port]['status'] == 'ok' else None

            odom = fresh('odom')
            def flag(port):
                data = fresh(port)
                return data['value'] if data else None

            if self.sensor_origin == "real":
                for port, name in JOINT_PORTS.items():
                    joint = joints[name]
                    unusable = (health[port]["status"] != "ok" or joint["abi_status"] != "fields_valid"
                                or joint.get("sensor_origin") != "real")
                    if unusable:
                        joint["feedback_valid"] = False
                        if name != "gripper":
                            joint["position_raw"] = dict(state="unknown", value=None,
                                reason=joint.get("feedback_reason") or "invalid_or_missing_joint_feedback")
                    for fact in joint.values():
                        if isinstance(fact, dict) and fact.get("state") in ("unknown","unsupported"):
                            fact["value"] = None

            # Preserve the original camera1 projection and its stale interval.
            det = self._slots['yolo_json']
            objects = []
            if det.data and health['yolo_json']['status'] != 'missing' and det.data['status'] == 'ok':
                objects = [dict(o, age_ms=health['yolo_json']['age_ms'],
                                track_session='det:' + det.epoch) for o in det.data['objects']]
            return freeze(dict(schema_version='jetmax.worldstate.v2', snapshot_id=f'{self.session}:{self._revision}',
                               generated_monotonic_ns=now, objects=objects, image=self._image(now),
                               cameras=cameras, joints=joints,
                               chassis=dict(odom=odom, chassis_odom_fresh=bool(odom),
                                            base_model='ideal_holonomic' if self.sensor_origin == 'sim_isaac' else None),
                               navigation=dict(slam_tracking_ok=flag('slam_tracking'), nav2_active=flag('nav2_active')),
                               clock=dict(use_sim_time=self.use_sim_time, freshness_clock='host_monotonic',
                                          sim_time_ns=(fresh('clock') or {}).get('sim_time_ns') if self.use_sim_time else None),
                               **self._joint_summary(joints, health),
                               sources={**health, 'scan': dict(status='missing', age_ms=None, error='not_configured')}))

    def capture_observation(self):
        """Copy the summary, receipts and two raw RGB assets under the same lock."""
        with self._lock:
            now = self.clock_ns()
            snapshot = plain(self.snapshot(now_ns=now))
            images, receipts = {}, {}
            if snapshot:
                # Legacy D04 can still display older messages; B04 evidence requires the selected ABI.
                receipts = {p: snapshot['sources'][p]['received_monotonic_ns'] for p in PORTS
                            if snapshot['sources'][p]['status'] == 'ok'}
                for port, name in JOINT_PORTS.items():
                    state = snapshot['joints'][name]
                    for field in ('position_raw', 'target_raw', 'target_deg', 'last_written_deg',
                                  'actual_opening_mm', 'measured_angle_deg', 'sensor_data_age_ms'):
                        fact = state.get(field)
                        if isinstance(fact, dict) and fact.get('state') in ('unknown', 'unsupported'):
                            fact['value'] = None
                    reason = None
                    if state['abi_status'] != 'fields_valid':
                        reason = 'abi_' + state['abi_status']
                    elif snapshot['sources'][port]['status'] != 'ok':
                        reason = 'source_stale_or_missing'
                    elif self.sensor_origin != 'unknown' and state['sensor_origin'] != self.sensor_origin:
                        reason = 'origin_mismatch'
                    if reason or (name != 'gripper' and not state.get('feedback_valid')):
                        receipts.pop(port, None)
                    if reason and name != 'gripper':
                        state.update(feedback_valid=False, feedback_reason=reason,
                                     position_raw={'state': 'unknown', 'value': None, 'reason': reason})
                for camera, (raw_port, _, _) in CAMERAS.items():
                    if snapshot['cameras'][camera]['raw']['available']:
                        images[camera] = self._slots[raw_port].jpeg
            return dict(snapshot=snapshot, images=images, received_monotonic_ns=receipts,
                        generation=self._generation, session=self.session)

    def raw_frame(self):
        """Freeze the raw ROS camera packet and its identity under one lock."""
        with self._lock:
            slot = self._slots['camera']
            now = self.clock_ns()
            health = self._health('camera', slot, now)
            if health['status'] != 'ok' or not slot.jpeg:
                return None
            stamp = slot.data.get('source_stamp_ns')
            source_age_ms = health['source_age_ms']
            identifier = f'rgb-{slot.epoch}-{slot.seq}'
            image = {'available': True, 'source': 'raw_camera', 'observation_id': identifier,
                     'source_epoch': slot.epoch, 'received_monotonic_ns': slot.received_ns,
                     'age_ms': max(source_age_ms or 0, health['age_ms']),
                     'source_stamp_ns': stamp, 'frame_id': slot.data['header_frame_id'],
                     'stream_id': 'camera', 'sha256': hashlib.sha256(slot.jpeg).hexdigest()}
            observation = {'source_id': 'jetmax.camera.rgb', 'source_epoch': slot.epoch,
                           'observation_id': identifier, 'health': {'status': 'ok'},
                           'age_ms': image['age_ms'], 'data': {'image': dict(image)}}
            return observation, image, slot.jpeg

    def latest_jpeg(self):
        """Human preview only: never use this method to satisfy a frame reference."""
        with self._lock:
            now = self.clock_ns()
            for source in ('yolo_jpg', 'camera'):
                slot = self._slots[source]
                if slot.jpeg and self._health(source, slot, now)['status'] != 'missing':
                    return slot.jpeg
            return None

    def jpeg_for(self, stream_id, frame_id):
        """Only the latest retained annotated JPEG can satisfy an exact reference."""
        with self._lock:
            image = self._image(self.clock_ns())
            if (image['available'] and image['stream_id'] == stream_id
                    and image['frame_id'] == frame_id):
                return self._slots['yolo_jpg'].jpeg
            return None

    def capture(self):
        """Private adapter input, captured atomically; no mutable slot escapes."""
        with self._lock:
            now = self.clock_ns()
            return dict(session=self.session, revision=self._revision, now_ns=now,
                        snapshot=self.snapshot(now_ns=now),
                        image=self._image(now),
                        slots={p: dict(data=copy.deepcopy(s.data), received_ns=s.received_ns,
                                       seq=s.seq, epoch=s.epoch, error=s.error,
                                       publisher_id=s.identity[2] if s.identity else None)
                               for p, s in self._slots.items()},
                        joints={joint: self._joint(p, self._slots[p], now)
                                for p, joint in JOINT_PORTS.items()})
