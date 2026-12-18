"""Real TopicBus, deterministic clocks; no device and no paid model calls."""
import json
from types import SimpleNamespace as NS
from unittest.mock import patch

from astrbot_ex.core.topic_bus import TopicBus
import test_world_state as fixtures
from test_world_state import detection, joint, VISION_SOURCE, JOINT_SOURCE
import importlib.util
from pathlib import Path


class PublicationTests(fixtures.Base):
    def setUp(self):
        super().setUp()
        from plugins.perception.worldstate import main as module
        self.handles = {p: fixtures.FakeHandle() for p in fixtures.PORTS}
        self.plugin = module.Plugin(NS(ros=NS(subscribe=lambda p: self.handles[p]), config={}))
        self.plugin.adapter.close()
        self.plugin.store, self.plugin.adapter = self.store, self.adapter
        self.plugin.on_load()
        self.addCleanup(self.plugin.on_unload)
        self.bus = TopicBus()
        self.plugin.context.topic_bus = self.bus
        self.plugin.context.config = {'pubsub': {'publish_enabled': True,
            'enabled_topics': ['worldstate.snapshot', 'worldstate.health']}}
        self.plugin.on_runtime_start()

    def tick(self, milliseconds=100):
        self.clock.advance(milliseconds)
        self.plugin.on_worker_step()

    def test_enabled_plugin_default_does_not_publish(self):
        self.plugin.context.config = {}
        self.tick()
        self.assertEqual(self.bus.list_topics(), [])

    def test_publish_switch_and_whitelist_both_required(self):
        ps = self.plugin.context.config['pubsub']
        ps['publish_enabled'] = False
        self.tick(); self.assertEqual(self.bus.list_topics(), [])
        ps.update(publish_enabled=True, enabled_topics=[])
        self.tick(); self.assertEqual(self.bus.list_topics(), [])
        ps['enabled_topics'] = ['worldstate.health']
        self.tick(); self.assertEqual(self.bus.list_topics(), ['worldstate.health'])

    def test_no_source_updates_only_heartbeat_advances(self):
        self.vision(); self.joints(); self.tick()
        before = self.bus.get_latest('worldstate.snapshot')
        with patch.object(self.store, 'capture', side_effect=AssertionError('no rebuild')):
            for _ in range(20): self.tick()
        self.assertIs(self.bus.get_latest('worldstate.snapshot'), before)
        health = self.bus.get_latest('worldstate.health')
        self.assertEqual(health.seq, 21)
        self.assertEqual(health.ttl_ms, 1000)
        self.assertIsNone(before.ttl_ms)
        self.assertEqual(health.payload['sources']['yolo_json']['status'], 'missing')

    def test_joint_updates_leave_visual_identity_and_age_intact(self):
        self.vision(); self.joints(); self.tick()
        old = self.obs(); old_seq = self.store.sources()['yolo_json']['seq']
        self.tick(1000)
        self.put('joint_base', joint(stamp=2, raw=501)); self.tick()
        new = self.obs()
        self.assertEqual(new['observation_id'], old['observation_id'])
        self.assertEqual(self.store.sources()['yolo_json']['seq'], old_seq)
        self.assertGreater(self.store.sources()['yolo_json']['age_ms'], 1000)

    def test_heartbeat_never_renews_d04_ttl(self):
        self.vision(); self.joints(); self.tick()
        for _ in range(101): self.tick()
        self.assertEqual(self.obs()['health']['status'], 'stale')
        self.assertEqual(self.obs(JOINT_SOURCE)['health']['status'], 'stale')
        self.assertTrue(self.bus.get_latest('worldstate.health').payload['active'])

    def test_source_sequences_separate_and_json_contains_no_jpeg(self):
        self.vision(); self.joints(); self.tick()
        first = self.bus.get_latest('worldstate.health')
        for _ in range(5): self.tick()
        last = self.bus.get_latest('worldstate.health')
        self.assertGreater(last.seq, first.seq)
        for port in ('yolo_json', 'joint_base'):
            self.assertEqual(first.payload['sources'][port]['seq'], last.payload['sources'][port]['seq'])
            self.assertEqual(first.payload['sources'][port]['stamp_ms'], last.payload['sources'][port]['stamp_ms'])
        serialized = json.dumps(self.bus.get_latest('worldstate.snapshot').payload, allow_nan=False)
        self.assertNotIn('TEST', serialized)
        self.assertNotIn('base64', serialized)

    def test_observations_do_not_read_bus(self):
        self.vision(); self.tick()
        with patch.object(self.bus, 'get_latest', side_effect=AssertionError('control bypass')):
            self.assertEqual(self.plugin.observations()[0]['source_id'], VISION_SOURCE)

    def test_bus_mutation_does_not_modify_store_or_d04(self):
        self.vision(); self.tick()
        self.bus.get_latest('worldstate.snapshot').payload['snapshot']['objects'][0]['label'] = 'bad'
        self.assertEqual(self.store.snapshot()['objects'][0]['label'], 'cup')
        self.assertEqual(self.obs()['data']['objects'][0]['label'], 'cup')

    def test_legacy_message_and_sdk_without_identity(self):
        event = self.event('joint_base', joint())
        del event.source_id
        self.assertTrue(self.store.ingest('joint_base', event))
        state = self.store.snapshot()['joints']['arm_base']
        self.assertTrue(state['feedback_valid'])
        self.assertIsNone(state['session_id'])

    def test_optional_hardware_session_changes_source_epoch(self):
        self.put('joint_base', joint(session_id='one'))
        before = self.store.sources()['joint_base']['source_epoch']
        self.put('joint_base', joint(session_id='two'))
        self.assertNotEqual(self.store.sources()['joint_base']['source_epoch'], before)

    def test_identical_joint_message_not_new_snapshot(self):
        msg = joint(); self.put('joint_base', msg); self.tick()
        version = self.store.version
        self.assertFalse(self.put('joint_base', msg))
        self.assertEqual(self.store.version, version)

    def test_stop_invalidates_and_restart_does_not_replay(self):
        self.vision(); self.tick(); old = self.store.session
        self.plugin.on_runtime_stop()
        self.assertFalse(self.bus.get_latest('worldstate.health').payload['active'])
        self.assertIsNone(self.bus.get_latest('worldstate.snapshot').payload['snapshot'])
        self.plugin.on_runtime_start(); self.tick()
        self.assertNotEqual(self.store.session, old)
        self.assertEqual(self.plugin.observations(), [])

    def test_publication_failure_is_visible(self):
        with patch.object(self.bus, 'publish_payload', side_effect=RuntimeError('offline')):
            self.tick()
        self.assertIn('offline', self.plugin.get_status()['publication_error'])

    def test_actor_tick_jitter_does_not_accumulate_heartbeat_drift(self):
        self.tick(0)
        for _ in range(20): self.tick(90)
        # 1.8 seconds: 18 deadlines after the initial publication, not 10.
        self.assertEqual(self.bus.get_latest('worldstate.health').seq, 19)

    def test_late_worker_emits_one_heartbeat_without_catchup_burst(self):
        self.tick(0); self.tick(5000)
        self.assertEqual(self.bus.get_latest('worldstate.health').seq, 2)
        self.tick(0)
        self.assertEqual(self.bus.get_latest('worldstate.health').seq, 2)

    def test_successful_health_does_not_hide_snapshot_failure(self):
        publish = self.bus.publish_payload
        def selective(topic, **kwargs):
            if topic == 'worldstate.snapshot': raise RuntimeError('snapshot unavailable')
            return publish(topic, **kwargs)
        with patch.object(self.bus, 'publish_payload', side_effect=selective):
            self.tick()
        self.assertIn('snapshot unavailable', self.plugin.get_status()['publication_error'])
        self.assertIsNotNone(self.bus.get_latest('worldstate.health'))

    def test_missing_ros_type_reported_by_subscription_error(self):
        self.plugin.context.ros.subscribe = lambda _: (_ for _ in ()).throw(ImportError('message unavailable'))
        self.plugin.on_load()
        self.assertIn('subscribe_failed', self.store.sources()['joint_base']['error'])


class SlowPortTests(fixtures.Base):
    def test_blocked_camera_does_not_delay_other_ports_or_health(self):
        import threading
        from plugins.perception.worldstate.main import Plugin
        handles = {p: fixtures.FakeHandle() for p in fixtures.PORTS}
        gate = threading.Event()
        handles["camera"].status = lambda: gate.wait(3)
        bus = TopicBus()
        plugin = Plugin(NS(ros=NS(subscribe=handles.get), topic_bus=bus, config={
            "pubsub": {"publish_enabled": True, "enabled_topics": ["worldstate.health"]}}))
        plugin.on_load()
        self.addCleanup(plugin.on_unload)
        self.addCleanup(gate.set)
        plugin.on_runtime_start()
        plugin.on_worker_step()
        self.assertFalse(gate.is_set())
        self.assertEqual(handles["yolo_json"].calls, 1)
        self.assertEqual(bus.get_latest("worldstate.health").seq, 1)
        self.assertEqual(handles["camera"].calls, 0)
