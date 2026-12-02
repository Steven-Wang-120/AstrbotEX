"""Offline tests: fake messages/clock/handles, real EX contract and loader code."""
from __future__ import annotations

import copy
import importlib.util
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest

from astrbot_ex.worldstate.jetmax.schema import PORTS, JOINT_PORTS, freeze, plain
from astrbot_ex.worldstate.jetmax.store import WorldStateStore
from astrbot_ex.worldstate.jetmax.adapter import D04Adapter, VISION_SOURCE, JOINT_SOURCE


class Clock:
    def __init__(self):
        self.ns = 100_000_000_000
    def now(self):
        return self.ns
    def wall(self):
        return 1800000000 + self.ns / 1e9
    def advance(self, ms):
        self.ns += round(ms * 1e6)


def detection(frame=1, stream='camera-session', status='ok', **kwargs):
    value = dict(timestamp=1800000100.0, stream_id=stream, frame_id=frame, status=status,
                 width=640, height=480, objects={'track7': dict(id='track7', name='cup', color='red',
                 conf=.9, bbox={'c': [0.1, 0.2], 'px': [100, 80, 200, 180]})})
    value.update(kwargs)
    return NS(data=json.dumps(value))


def image(frame=1, stream='camera-session', *, annotated=True, body=b'\xff\xd8TEST\xff\xd9'):
    return NS(format='jpeg', data=body,
              header=NS(frame_id=f'{stream}:{frame}' if annotated else 'camera_optical_frame',
                        stamp=NS(sec=1800000100, nanosec=frame)))


def joint(name='arm_base', *, stamp=1, raw=500, age=10.0, valid=True, **kwargs):
    msg = dict(joint=name, backend='real', phase='idle', goal_id='', control_enabled=False,
               motion_configured=False, feedback_valid=valid, position_raw=raw,
               received_at=NS(sec=1800000100, nanosec=stamp), published_at=NS(sec=1800000100, nanosec=0),
               receipt_age_ms=age, query_duration_ms=2.0, sensor_timestamp_available=False,
               command_written=False, target_raw=500, target_deg=float('nan'),
               last_written_deg=float('nan'), measured_angle_valid=False, measured_angle_deg=float('nan'),
               stop_state='idle', physical_stop_confirmed=False, error='')
    msg.update(kwargs)
    return NS(**msg)


class Base(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.store = WorldStateStore(clock_ns=self.clock.now, wall_clock=self.clock.wall)
        self.adapter = D04Adapter(self.store)
        self.addCleanup(self.adapter.close)
    def event(self, port, message, **kw):
        fields = dict(message=message, received_monotonic_ns=self.clock.now(), generation=1,
                      binding_generation=1, source_id='gid-' + port)
        fields.update(kw)
        return NS(**fields)
    def put(self, port, message, **kw):
        return self.store.ingest(port, self.event(port, message, **kw))
    def vision(self, frame=1, **kw):
        self.put('yolo_json', detection(frame, **kw))
        self.put('yolo_jpg', image(frame, stream=kw.get('stream', 'camera-session')))
    def joints(self):
        for port, name in JOINT_PORTS.items():
            self.put(port, joint(name, valid=name != 'gripper',
                                 last_written_deg=75.0 if name == 'gripper' else float('nan')))
    def obs(self, source=VISION_SOURCE):
        return next(o for o in self.adapter.snapshot() if o['source_id'] == source)
    def target(self, observation):
        data = observation['data']
        obj = data['objects'][0]
        return dict(observation_id=observation['observation_id'], source_epoch=observation['source_epoch'],
                    stream_id=data['stream_id'], track_session=obj['track_session'], object_id=obj['object_id'])


class StoreTests(Base):
    def test_fresh_raw_evidence_without_yolo_and_stale_source_rejection(self):
        import hashlib
        frame = image(1)
        frame.header.stamp = NS(sec=int(self.clock.wall()), nanosec=0)
        self.put('camera', frame)
        observation, meta, jpeg = self.store.raw_frame()
        self.assertEqual(jpeg, bytes(frame.data))
        self.assertEqual(meta['sha256'], hashlib.sha256(jpeg).hexdigest())
        self.assertEqual(observation['observation_id'], meta['observation_id'])
        self.assertEqual(observation['source_epoch'], meta['source_epoch'])
        self.assertEqual(meta['received_monotonic_ns'], self.clock.now())
        self.clock.advance(601)
        self.assertIsNone(self.store.raw_frame())
        frame.header.stamp.sec -= 1
        self.put('camera', frame)
        self.assertIsNone(self.store.raw_frame())

    def test_empty_and_optional_radar(self):
        self.assertIsNone(self.store.snapshot())
        self.assertEqual(self.store.sources()['scan']['status'], 'missing')
        self.assertEqual(self.adapter.snapshot(), [])
    def test_frame_scoped_id_keeps_upstream_id(self):
        self.vision()
        obj = self.store.snapshot()['objects'][0]
        self.assertEqual(obj['object_id'], 'front-1:0')
        self.assertEqual(obj['source_object_id'], 'track7')
        self.vision(2)
        self.assertEqual(self.store.snapshot()['objects'][0]['object_id'], 'front-2:0')
    def test_snapshot_immutable_and_json_finite(self):
        self.vision(); self.joints()
        snapshot = self.store.snapshot()
        with self.assertRaises(TypeError):
            snapshot['objects'][0]['label'] = 'changed'
        detached = plain(snapshot)
        detached['objects'][0]['label'] = 'changed'
        self.assertEqual(self.store.snapshot()['objects'][0]['label'], 'cup')
        json.dumps(detached, allow_nan=False)
    def test_snapshot_read_does_not_change_identity(self):
        self.vision()
        before = self.store.snapshot()
        self.clock.advance(10)
        after = self.store.snapshot()
        self.assertEqual(before['snapshot_id'], after['snapshot_id'])
        self.assertGreater(after['objects'][0]['age_ms'], before['objects'][0]['age_ms'])
    def test_health_boundaries(self):
        for port, msg, fresh, missing in [
                ('joint_base', joint(), 150, 300), ('camera', image(annotated=False), 600, 1000),
                ('yolo_json', detection(), 800, 1500), ('yolo_jpg', image(), 800, 1500)]:
            with self.subTest(port=port):
                self.store.reset()
                if port == 'camera':
                    sec, ns = divmod(round(self.clock.wall() * 1e9), 10**9)
                    msg.header.stamp = NS(sec=sec, nanosec=ns)
                self.put(port, msg)
                self.clock.advance(fresh)
                self.assertEqual(self.store.sources()[port]['status'], 'ok')
                self.clock.advance(.001)
                self.assertEqual(self.store.sources()[port]['status'], 'stale')
                self.clock.advance(missing - fresh)
                self.assertEqual(self.store.sources()[port]['status'], 'missing')
    def test_consume_delay_is_not_new_receipt(self):
        event = self.event('yolo_json', detection())
        self.clock.advance(900)
        self.store.ingest('yolo_json', event)
        self.assertEqual(self.store.sources()['yolo_json']['age_ms'], 900)
        self.assertEqual(self.store.sources()['yolo_json']['status'], 'stale')
    def test_duplicate_detection_does_not_renew_age(self):
        msg = detection(); self.put('yolo_json', msg)
        self.clock.advance(900)
        self.assertFalse(self.put('yolo_json', msg))
        self.assertEqual(self.store.sources()['yolo_json']['age_ms'], 900)
    def test_parse_error_revokes_previous_good_objects(self):
        self.vision()
        self.assertFalse(self.put('yolo_json', NS(data='{bad')))
        self.assertEqual(self.store.snapshot()['objects'], ())
        self.assertTrue(self.store.sources()['yolo_json']['error'])
        self.assertEqual(self.obs()['health']['status'], 'error')
    def test_arbitrary_upstream_status_needs_no_dimensions(self):
        self.vision()
        msg = NS(data=json.dumps(dict(stream_id='camera-session', frame_id=2, status='custom_failure')))
        self.assertTrue(self.put('yolo_json', msg))
        self.assertEqual(self.store.snapshot()['objects'], ())
        self.assertIn('custom_failure', self.store.sources()['yolo_json']['error'])
        self.assertEqual(self.obs()['health']['status'], 'error')
    def test_source_switch_retires_old_publisher(self):
        self.put('yolo_json', detection(), source_id='old')
        old = self.obs()['source_epoch']
        self.put('yolo_json', detection(2), source_id='new')
        self.assertNotEqual(self.obs()['source_epoch'], old)
        self.assertFalse(self.put('yolo_json', detection(3), source_id='old'))
        self.assertEqual(self.obs()['data']['frame_id'], 'front-2')
    def test_binding_change_invalidates_cache_and_late_packet(self):
        self.store.transport('joint_base', dict(resource_created=True, state='active',
                                               environment_generation=1, binding_generation=1))
        self.put('joint_base', joint())
        self.store.transport('joint_base', dict(resource_created=True, state='active',
                                               environment_generation=1, binding_generation=2))
        self.assertEqual(self.store.sources()['joint_base']['status'], 'missing')
        self.assertFalse(self.put('joint_base', joint()))
        self.assertTrue(self.put('joint_base', joint(), binding_generation=2))
    def test_reset_removes_images_and_old_observations(self):
        self.vision(); old = self.obs()['observation_id']
        self.store.reset()
        self.assertIsNone(self.store.latest_jpeg())
        self.assertEqual(self.adapter.snapshot(), [])
        self.vision()
        self.assertNotEqual(old, self.obs()['observation_id'])
    def test_invalid_binding_generation_is_visible(self):
        self.assertFalse(self.put('yolo_json', detection(), generation=[]))
        self.assertIn('invalid_binding_generation', self.store.sources()['yolo_json']['error'])
    def test_snapshot_concurrent_with_ingest_is_consistent(self):
        from concurrent.futures import ThreadPoolExecutor
        self.vision()
        def writer():
            for i in range(2, 100):
                self.put('yolo_json', detection(i))
        def reader():
            for _ in range(150):
                snap = plain(self.store.snapshot())
                json.dumps(snap, allow_nan=False)
                for obj in snap['objects']:
                    self.assertTrue(obj['object_id'].startswith('front-'))
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(writer), pool.submit(reader)]
            for job in jobs:
                job.result(timeout=5)
    def test_object_budget_truncates_explicitly(self):
        obj = json.loads(detection().data)['objects']['track7']
        objects = {f'id{i}': {**obj, 'id': f'id{i}'} for i in range(70)}
        self.put('yolo_json', detection(objects=objects))
        self.assertEqual(len(self.obs()['data']['objects']), 64)
        self.assertTrue(self.obs()['data']['truncated'])
        self.assertFalse(self.store.snapshot()['cameras']['camera1']['detections_complete'])
    def test_nonfinite_duplicate_keys_and_oversized_json_rejected(self):
        for payload in ['{"a":1,"a":2}', '{"x":NaN}', 'x' * 65537]:
            self.assertFalse(self.put('yolo_json', NS(data=payload)))
    def test_wrong_joint_does_not_fill_other_slot(self):
        self.assertFalse(self.put('joint_base', joint('arm_elbow')))
        self.assertEqual(self.store.sources()['joint_base']['status'], 'missing')
    def test_zero_is_valid_but_missing_raw_zero_is_not(self):
        self.put('joint_base', joint(raw=0))
        position = self.store.snapshot()['joints']['arm_base']['position_raw']
        self.assertEqual(position['state'], 'measured')
        self.assertEqual(position['value'], 0)
        self.put('joint_base', joint(raw=0, valid=False, stamp=2))
        self.assertNotIn('value', self.store.snapshot()['joints']['arm_base']['position_raw'])
    def test_repeated_joint_publication_does_not_refresh_feedback(self):
        self.put('joint_base', joint())
        self.clock.advance(550)
        self.put('joint_base', joint(age=10))
        state = self.store.snapshot()['joints']['arm_base']
        self.assertEqual(state['feedback_seq'], 1)
        self.assertEqual(state['receipt_age_ms'], 560)
        self.assertFalse(state['feedback_valid'])
        self.assertEqual(self.store.sources()['joint_base']['status'], 'ok')
        self.assertEqual(state['source_feedback_valid'], True)
    def test_new_receipt_advances_sample_counter(self):
        self.put('joint_base', joint())
        self.clock.advance(100)
        self.put('joint_base', joint(stamp=2, raw=502))
        self.assertEqual(self.store.snapshot()['joints']['arm_base']['feedback_seq'], 2)
    def test_changed_position_same_stamp_rejected(self):
        self.put('joint_base', joint())
        self.assertFalse(self.put('joint_base', joint(raw=700)))
        self.assertIn('without_new_receipt', self.store.sources()['joint_base']['error'])
    def test_gripper_command_not_measurement(self):
        self.put('joint_gripper', joint('gripper', valid=True, last_written_deg=75.0,
                                       physical_stop_confirmed=True, measured_angle_deg=75))
        state = self.store.snapshot()['joints']['gripper']
        self.assertFalse(state['feedback_valid'])
        self.assertEqual(state['position_raw']['state'], 'unsupported')
        self.assertEqual(state['last_written_deg']['state'], 'command')
        self.assertFalse(state['physical_stop_confirmed'])
    def test_command_target_is_separate_from_measured_position(self):
        self.put('joint_base', joint(raw=480, target_raw=520, goal_id='goal-test', control_enabled=True))
        state = self.store.snapshot()['joints']['arm_base']
        self.assertEqual(state['position_raw']['value'], 480)
        self.assertEqual(state['target_raw'], {'state': 'command', 'value': 520, 'unit': 'raw'})
        self.assertTrue(state['control_enabled'])
    def test_query_time_not_sensor_age(self):
        self.put('joint_base', joint(query_duration_ms=2.5))
        state = self.store.snapshot()['joints']['arm_base']
        self.assertEqual(state['query_duration_ms'], 2.5)
        self.assertFalse(state['sensor_timestamp_available'])
        self.assertEqual(state['sensor_data_age_ms']['state'], 'unsupported')


class ImageTests(Base):
    def test_exact_reference(self):
        self.vision()
        observation = self.obs()
        self.assertEqual(observation['data']['image']['match'], 'exact')
        self.assertIsNotNone(self.adapter.jpeg_for_observation(observation['observation_id']))
    def test_lagged_reference_keeps_actual_frame(self):
        self.vision(1)
        self.clock.advance(100)
        self.put('yolo_json', detection(2))
        meta = self.store.snapshot()['image']
        self.assertEqual(meta['match'], 'lagged')
        self.assertEqual(meta['frame_id'], 'front-1')
        self.assertEqual(meta['lag_frames'], 1)
        self.assertIsNone(self.store.jpeg_for('camera-session', 'front-2'))
    def test_camera_frame_name_is_not_detection_id(self):
        self.put('camera', image(annotated=False))
        self.put('yolo_json', detection())
        self.assertFalse(self.store.snapshot()['image']['available'])
        self.assertIsNotNone(self.store.latest_jpeg())
    def test_mismatched_stream_and_future_image(self):
        self.vision()
        self.put('yolo_jpg', image(2, stream='other'))
        self.assertFalse(self.store.snapshot()['image']['available'])
        self.store.reset(); self.vision()
        self.put('yolo_jpg', image(2))
        self.assertFalse(self.store.snapshot()['image']['available'])
    def test_old_observation_cannot_fetch_latest_image(self):
        self.vision(); old = self.obs()['observation_id']
        self.vision(2)
        self.assertIsNone(self.adapter.jpeg_for_observation(old))
    def test_publisher_restart_does_not_reuse_old_image(self):
        self.vision(); self.clock.advance(5)
        self.put('yolo_json', detection(1), source_id='restarted')
        self.assertFalse(self.store.snapshot()['image']['available'])
    def test_invalid_and_oversized_jpeg(self):
        for data in [b'not a jpeg', b'\xff\xd8' + b'x' * (512 * 1024) + b'\xff\xd9']:
            self.assertFalse(self.put('yolo_jpg', image(body=data)))
        self.assertIsNone(self.store.latest_jpeg())
    def test_new_jpeg_does_not_mutate_frozen_observation(self):
        self.put('yolo_json', detection())
        original = self.obs()
        self.put('yolo_jpg', image())
        current = self.obs()
        self.assertEqual(original, current)
        self.assertIsNone(self.adapter.jpeg_for_observation(original['observation_id']))


class AdapterTests(Base):
    def test_real_envelope_and_target_contract(self):
        from astrbot_ex.core.decision.models import ObservationEnvelope
        self.vision(); self.joints()
        for observation in self.adapter.snapshot():
            ObservationEnvelope.parse(observation)
            json.dumps(observation, allow_nan=False)
        self.assertEqual(self.adapter.validate_target(self.target(self.obs()))[1], '')
    def test_partial_target_ref_rejected(self):
        self.vision()
        self.assertEqual(self.adapter.validate_target({'object_id': 'front-1:0'})[1], 'target_binding_incomplete')
    def test_new_frame_requires_new_binding(self):
        self.vision(); reference = self.target(self.obs())
        self.vision(2)
        self.assertEqual(self.adapter.validate_target(reference)[1], 'target_observation_changed')
    def test_same_frame_id_stable_across_reads(self):
        self.vision(); before = self.obs()
        self.clock.advance(500)
        after = self.obs()
        self.assertEqual(before['observation_id'], after['observation_id'])
        self.assertGreater(after['age_ms'], before['age_ms'])
    def test_diagnostic_missing_does_not_change_visual_ttl(self):
        self.vision(); reference = self.target(self.obs())
        self.clock.advance(2000)
        self.assertEqual(self.store.sources()['yolo_json']['status'], 'missing')
        self.assertEqual(self.obs()['health']['status'], 'ok')
        self.assertEqual(self.adapter.validate_target(reference)[1], '')
        self.clock.advance(8100)
        self.assertEqual(self.obs()['health']['status'], 'stale')
        self.assertEqual(self.adapter.validate_target(reference)[1], 'observation_expired')
    def test_joint_ttl_includes_age_and_requires_all_four_sources(self):
        self.put('joint_base', joint())
        self.assertEqual(self.obs(JOINT_SOURCE)['health']['status'], 'error')
        self.joints(); self.assertEqual(self.obs(JOINT_SOURCE)['health']['status'], 'ok')
        self.clock.advance(501)
        self.assertEqual(self.obs(JOINT_SOURCE)['health']['status'], 'stale')
    def test_mutating_output_does_not_change_existing_store(self):
        self.vision(); o = self.obs(); o['data']['objects'][0]['label'] = 'changed'
        self.assertEqual(self.obs()['data']['objects'][0]['label'], 'cup')
    def test_close_revokes_observations(self):
        self.vision(); self.adapter.close()
        self.assertEqual(self.adapter.snapshot(), [])
        self.assertEqual(self.adapter.validate_target({})[1], 'observation_missing')


class FakeHandle:
    def __init__(self):
        self.latest = None
        self.closed = False
        self.calls = 0
        self.current = dict(resource_created=True, state='active', environment_generation=1, binding_generation=1)
    def status(self):
        return self.current
    def take_latest(self):
        self.calls += 1
        value, self.latest = self.latest, None
        return value
    def close(self):
        self.closed = True


class PluginTests(Base):
    def setUp(self):
        super().setUp()
        from astrbot_ex.worldstate.jetmax import main as module
        self.handles = {p: FakeHandle() for p in PORTS}
        self.plugin = module.Plugin(NS(ros=NS(subscribe=lambda p: self.handles[p]), config={}))
        self.plugin.adapter.close()
        self.plugin.store = self.store
        self.plugin.adapter = self.adapter
        self.plugin.on_load()
        self.addCleanup(self.plugin.on_unload)
    def test_no_consumption_until_runtime_start(self):
        self.plugin.on_worker_step()
        self.assertTrue(all(h.calls == 0 for h in self.handles.values()))
    def test_lifecycle_and_prestart_queue_discard(self):
        self.handles['yolo_json'].latest = self.event('yolo_json', detection())
        self.clock.advance(1); self.plugin.on_runtime_start(); self.plugin.on_worker_step()
        self.assertIsNone(self.plugin.snapshot())
        self.clock.advance(1)
        self.handles['yolo_json'].latest = self.event('yolo_json', detection(2))
        self.plugin.on_worker_step()
        self.assertEqual(len(self.plugin.snapshot()['objects']), 1)
        self.plugin.on_runtime_stop()
        self.assertIsNone(self.plugin.snapshot())
        self.assertEqual(self.plugin.observations(), [])
    def test_unavailable_and_handle_failure_are_visible(self):
        self.plugin.on_runtime_start()
        self.handles['camera'].current['resource_created'] = False
        self.plugin.on_worker_step()
        self.assertIn('transport_', self.plugin.sources()['camera']['error'])
        self.handles['yolo_json'].status = lambda: (_ for _ in ()).throw(RuntimeError('broken'))
        self.plugin.on_worker_step()
        self.assertIn('subscription_failed', self.plugin.sources()['yolo_json']['error'])
    def test_transport_error_does_not_consume_even_if_resource_exists(self):
        self.plugin.on_runtime_start()
        self.handles['yolo_json'].latest = self.event('yolo_json', detection())
        self.handles['yolo_json'].current['state'] = 'error'
        self.plugin.on_worker_step()
        self.assertIsNone(self.plugin.snapshot())
        self.assertEqual(self.handles['yolo_json'].calls, 0)
        self.assertEqual(self.plugin.sources()['yolo_json']['error'], 'transport_error')
    def test_unload_closes_own_handles(self):
        self.plugin.on_unload()
        self.assertTrue(all(h.closed for h in self.handles.values()))
    def test_manifest_accepted_by_actual_loader(self):
        from astrbot_ex.core.local_plugins import LocalPluginManager
        from astrbot_ex.core.plugin_registry import PluginRegistry
        from astrbot_ex.core.event_bus import EventBus
        from astrbot_ex.core.topic_bus import TopicBus
        root = Path(__file__).resolve().parents[2] / 'astrbot_ex/worldstate/jetmax'
        with tempfile.TemporaryDirectory() as tmp:
            manager = LocalPluginManager(plugins_root=Path(tmp) / 'plugins', state_path=Path(tmp) / 'state.json',
                                         registry=PluginRegistry(), event_bus=EventBus(), topic_bus=TopicBus())
            manifest = manager._load_manifest(root)
            manager._validate_manifest(manifest)
            self.assertEqual(manifest.id, 'worldstate')
            self.assertFalse(manifest.enabled_default)
            self.assertTrue(all(p['direction'] == 'subscribe' for p in manifest.ros2_ports))
            self.assertEqual({p['id'] for p in manifest.ros2_ports}, set(PORTS))
            manager._discover_plugin_dir(root, None, {})
            record = manager.records['worldstate']
            entry = manager._import_module(record)
            plugin = manager._create_plugin(entry, record, config={})
            plugin.on_load()
            self.assertIsNone(plugin.snapshot())
            plugin.on_unload()
