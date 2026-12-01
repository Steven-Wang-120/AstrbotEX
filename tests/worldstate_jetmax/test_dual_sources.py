"""Offline B04 contracts use the EX port parser and controllable ROS-shaped inputs."""
import hashlib
import json
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS

from astrbot_ex.core.environments.contracts import normalize_bindings, parse_ports
from astrbot_ex.worldstate.jetmax.schema import JOINT_PORTS, PORTS, camera_point
from astrbot_ex.worldstate.jetmax.store import WorldStateStore
from test_world_state import Base, detection, image, joint

PLUGIN = Path(__file__).resolve().parents[2] / 'astrbot_ex/worldstate/jetmax'


def measured(name='arm_base', **values):
    defaults = dict(session_id='driver-1', tolerance_raw=8 if name != 'gripper' else -1,
                    write_started_ns=0, write_finished_ns=0, backend='fake')
    return joint(name, **{**defaults, **values})


def depth_frame(point):
    message = detection()
    payload = json.loads(message.data)
    payload['objects']['track7']['position_3d'] = point
    return NS(data=json.dumps(payload))


class DualSourceTests(Base):
    def setUp(self):
        super().setUp()
        self.store = WorldStateStore(clock_ns=self.clock.now, wall_clock=self.clock.wall,
                                     sensor_origin='fake')

    def test_scoped_targets_raw_jpeg_pairs_and_stored_hashes(self):
        self.put('yolo_json', detection())
        self.put('yolo2_json', detection())
        self.put('camera', image(annotated=False))
        self.clock.advance(30)
        self.put('camera2', image())
        self.put('yolo_jpg', image())
        captured = self.store.capture_observation()
        a, b = captured['snapshot']['cameras'].values()
        self.assertNotEqual(a['objects'][0]['target_ref'], b['objects'][0]['target_ref'])
        self.assertEqual(a['raw']['pairing'], 'unpaired')
        self.assertEqual(b['raw']['pairing'], 'paired')
        self.assertEqual(a['annotated']['pairing'], 'paired')
        for camera, data in captured['images'].items():
            expected = captured['snapshot']['cameras'][camera]['raw']['sha256']
            self.assertEqual(expected, hashlib.sha256(data).hexdigest())
        self.put('camera2', image(2, body=b'\xff\xd8changed\xff\xd9'))
        self.assertNotEqual(captured['images'], self.store.capture_observation()['images'])
        self.assertEqual(captured['received_monotonic_ns']['yolo2_json'], self.clock.now()-30_000_000)

    def test_captured_sources_expose_the_receivers_freshness_limits(self):
        self.put('camera', image())
        self.put('joint_base', measured())
        sources = self.store.capture_observation()['snapshot']['sources']
        self.assertEqual(sources['camera']['fresh_limit_ms'], 600)
        self.assertEqual(sources['joint_base']['fresh_limit_ms'], 150)
        self.clock.advance(151)
        self.assertEqual(self.store.sources()['joint_base']['status'], 'stale')

    def test_joint_state_shape_hash_and_bindings(self):
        source = Path(__file__).with_name('JointState.msg')
        self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(),
                         '5f3b6cd7605aa209fb99360460e0da286c477304b2dba2f42e0617b958673d61')
        ports = parse_ports(json.loads((PLUGIN / 'plugin.json').read_text())['ros2'])
        bindings = normalize_bindings(ports, json.loads((PLUGIN / 'bindings.example.json').read_text()))
        self.assertEqual(set(bindings), set(PORTS))
        for p in JOINT_PORTS:
            self.assertEqual(bindings[p]['qos']['preset'], 'reliable_volatile')
        self.assertFalse(bindings['odom']['enabled'])
        self.assertFalse(bindings['nav2_active']['enabled'])
        self.assertTrue(all(p['direction'] == 'subscribe' for p in ports))

    def test_missing_and_malformed_joint_abi_fail_closed(self):
        self.put('joint_base', joint())
        state = self.store.capture_observation()
        j = state['snapshot']['joints']['arm_base']
        self.assertEqual(j['abi_status'], 'schema_mismatch')
        self.assertFalse(j['feedback_valid'])
        self.assertNotIn('joint_base', state['received_monotonic_ns'])
        for args, issue in [(dict(tolerance_raw=True), 'tolerance_raw'),
                            (dict(write_started_ns=2,write_finished_ns=1), 'write_interval'),
                            (dict(session_id=''), 'session_id')]:
            self.store.reset()
            self.put('joint_base', measured(**args))
            j = self.store.capture_observation()['snapshot']['joints']['arm_base']
            self.assertIn(issue, j['abi_issues'])
            self.assertFalse(j['feedback_valid'])

    def test_skew_phases_and_mixed_driver_sessions(self):
        for port, name in JOINT_PORTS.items():
            self.put(port, measured(name))
            self.clock.advance(5)
        snapshot = self.store.capture_observation()['snapshot']
        self.assertTrue(snapshot['all_joints_idle'])
        self.assertEqual(snapshot['max_joint_skew_ms'], 15)
        self.assertFalse(snapshot['in_flight_commands'])
        self.put('joint_base', measured(phase='executing', goal_id='running'))
        snapshot = self.store.capture_observation()['snapshot']
        self.assertFalse(snapshot['all_joints_idle'])
        self.assertEqual(snapshot['in_flight_commands'][0]['goal_id'], 'running')
        self.put('joint_base', measured(session_id='new'))
        self.assertIsNone(self.store.snapshot()['all_joints_idle'])
        self.clock.advance(180)
        self.assertIn('joint_base', self.store.snapshot()['stale_sources'])
        self.assertNotIn('joint_base', self.store.capture_observation()['received_monotonic_ns'])

    def test_no_renewal_from_repeated_feedback_or_mixed_sensor_origin(self):
        self.put('joint_base', measured(age=100))
        self.clock.advance(401)
        self.put('joint_base', measured(age=1))
        packet = self.store.capture_observation()
        self.assertFalse(packet['snapshot']['joints']['arm_base']['feedback_valid'])
        self.assertNotIn('joint_base', packet['received_monotonic_ns'])
        self.put('joint_elbow', measured('arm_elbow', backend='real'))
        j = self.store.capture_observation()['snapshot']['joints']['arm_elbow']
        self.assertEqual(j['sensor_origin'], 'real')
        self.assertEqual(j['feedback_reason'], 'origin_mismatch')

    def test_camera_epoch_restarts_and_window(self):
        self.put('yolo2_json', detection(9))
        self.put('yolo2_jpg', image(9))
        view = self.store.snapshot()['cameras']['camera2']
        initial = view['objects'][0]['target_ref']
        self.clock.advance(1)
        self.put('yolo2_json', detection(9), source_id='restarted')
        view = self.store.snapshot()['cameras']['camera2']
        self.assertNotEqual(initial, view['objects'][0]['target_ref'])
        self.assertEqual(view['annotated']['pairing'], 'unpaired')
        self.clock.advance(101)
        self.put('camera2', image(9))
        self.assertEqual(self.store.snapshot()['cameras']['camera2']['raw']['pairing'], 'unpaired')
        self.clock.advance(1600)
        self.assertEqual(self.store.capture_observation()['images'], {})

    def test_only_valid_camera_frame_metric_depth_is_projected(self):
        point = dict(frame_id='gemini_optical', valid=True, x_m=0., y_m=-.01, z_m=.21)
        self.put('yolo_json', depth_frame(point))
        self.put('yolo2_json', depth_frame(point))
        a, b = self.store.capture_observation()['snapshot']['cameras'].values()
        self.assertEqual(a['objects'][0]['camera_position_m']['z_m'], .21)
        self.assertIsNone(b['objects'][0]['camera_position_m']['z_m'])
        self.store.reset()
        self.put('yolo_json', depth_frame({**point, 'reason': 'out_of_range'}))
        point = self.store.snapshot()['cameras']['camera1']['objects'][0]['camera_position_m']
        self.assertIsNone(point['z_m'])
        self.assertEqual(point['reason'], 'out_of_range')
        invalid = image()
        invalid.format = '16UC1; compressedDepth jpeg'
        self.assertFalse(self.put('camera', invalid))
        self.assertFalse(self.store.capture_observation()['images'])

    def test_rewind_retires_target_and_invalidates_queued_old_frame(self):
        self.store = WorldStateStore(clock_ns=self.clock.now, wall_clock=self.clock.wall,
                                     sensor_origin='sim_isaac', use_sim_time=True)
        def tick(sec):
            self.put('clock', NS(clock=NS(sec=sec, nanosec=0)))
        self.put('camera', image())
        self.assertFalse(self.store.capture_observation()['images'])
        tick(20)
        self.assertFalse(self.store.capture_observation()['images'])
        self.assertEqual(self.store.sources()['camera']['error'], 'invalid_sim_time_stamp')
        raw = image()
        raw.header.stamp = NS(sec=20, nanosec=0)
        self.put('camera2', raw)
        self.put('yolo2_json', detection())
        packet = self.store.capture_observation()
        self.assertEqual(packet['snapshot']['sources']['camera2']['sensor_origin'], 'sim_isaac')
        self.assertEqual(packet['snapshot']['clock']['sim_time_ns'], 20_000_000_000)
        queued = self.event('camera2', raw)
        self.clock.advance(1)
        tick(0)
        restarted = self.store.capture_observation()
        self.assertNotEqual(packet['session'], restarted['session'])
        self.assertFalse(restarted['images'])
        self.assertFalse(self.store.ingest('camera2', queued))

    def test_odom_and_nav_only_from_measured_and_fresh_sources(self):
        self.assertFalse(self.put('odom', NS(data='last_commanded_speed')))
        self.put('slam_tracking', NS(data=False))
        self.put('nav2_active', NS(data=True))
        vec = NS(x=0.0, y=0.0, z=0.0)
        msg = NS(header=NS(frame_id='odom',stamp=NS(sec=1,nanosec=0)), child_frame_id='base_link',
                 pose=NS(pose=NS(position=vec, orientation=NS(x=0.,y=0.,z=0.,w=1.))),
                 twist=NS(twist=NS(linear=vec,angular=vec)))
        self.assertTrue(self.put('odom', msg))
        view = self.store.capture_observation()['snapshot']
        self.assertTrue(view['chassis']['chassis_odom_fresh'])
        self.assertEqual(view['chassis']['odom']['frame_id'], 'odom')
        self.assertEqual(view['navigation'], {'slam_tracking_ok': False, 'nav2_active': True})
        self.clock.advance(801)
        view = self.store.capture_observation()['snapshot']
        self.assertIsNone(view['chassis']['odom'])
        self.assertIsNone(view['navigation']['nav2_active'])

    def test_new_generation_does_not_mix_sources(self):
        self.put('camera', image())
        old = self.store.capture_observation()
        self.put('camera2', image(), generation=2)
        current = self.store.capture_observation()
        self.assertEqual(current['generation'], 2)
        self.assertNotEqual(old['session'], current['session'])
        self.assertEqual(set(current['images']), {'camera2'})
        self.assertFalse(self.put('camera', image(), generation=1))

    def test_real_reading_pairs_frames_and_requires_post_terminal_receipts(self):
        from astrbot_ex.jetmax_language.live import LiveObservations, ObservationUnavailable
        self.store.sensor_origin = "real"
        self.put("yolo_json", detection())
        self.put("camera", image())
        source = LiveObservations(self.store.capture_observation, self.clock.now)
        before = source.read()
        self.assertEqual(before.snapshot["cameras"]["camera1"]["objects"][0]["label"], "cup")
        self.clock.advance(1)
        fence = self.clock.now()
        with self.assertRaises(ObservationUnavailable):
            source.after(before, "terminal-event", fence, ["camera"])
        self.put("camera", image(2, body=b'\xff\xd8after\xff\xd9'))
        after = source.after(before, "terminal-event", fence, ["camera"])
        self.assertNotEqual(before.images["camera1"], after.images["camera1"])
        self.assertEqual(after.snapshot["cameras"]["camera1"]["raw"]["pairing"], "unpaired")

    def test_raw_header_age_and_per_binding_clock_domain(self):
        old = image()
        old.header.stamp = NS(sec=2, nanosec=0)
        self.put('camera', old)
        self.assertIsNone(self.store.raw_frame())
        self.assertNotIn('camera1', self.store.capture_observation()['images'])
        self.assertEqual(self.store.sources()['camera']['error'], 'source_stamp_stale')
        future = image(2)
        future.header.stamp.sec += 3000
        self.assertFalse(self.put('camera', future))
        self.assertTrue(self.put('camera', image(3)))
        self.assertIn('camera1', self.store.capture_observation()['images'])
        self.store = WorldStateStore(clock_ns=self.clock.now, wall_clock=self.clock.wall,
                                     sensor_origin='fake', source_clock_domains={'camera': 'source_only'})
        self.put('camera', old)
        fact = self.store.sources()['camera']
        self.assertIsNone(fact['source_age_ms'])
        self.assertEqual(fact['source_time_domain'], 'source_only')
        self.assertIn('camera1', self.store.capture_observation()['images'])
        self.clock.advance(800)
        self.assertFalse(self.put('camera', old))
        self.assertNotIn('camera1', self.store.capture_observation()['images'])

    def test_joint_receipt_regression_and_replay_after_bad_payload(self):
        self.put('joint_base', measured(stamp=332, raw=500))
        self.clock.advance(1000)
        self.assertFalse(self.put('joint_base', measured(stamp=12, raw=400, age=1)))
        self.assertNotIn('joint_base', self.store.capture_observation()['received_monotonic_ns'])
        self.store.fail('joint_base', 'invalid_payload')
        self.assertFalse(self.put('joint_base', measured(stamp=12, raw=400, age=1)))
        self.put('joint_base', measured(stamp=332, raw=500, age=1))
        self.assertFalse(self.store.capture_observation()['snapshot']['joints']['arm_base']['feedback_valid'])
        self.assertTrue(self.put('joint_base', measured(stamp=12, raw=400, age=1, session_id='new-session')))

    def test_odometry_needs_a_new_header_and_respects_configured_source_time(self):
        vec = NS(x=0., y=0., z=0.)
        msg = NS(header=NS(frame_id='odom', stamp=NS(sec=1,nanosec=0)), child_frame_id='base_link',
                 pose=NS(pose=NS(position=vec,orientation=NS(x=0.,y=0.,z=0.,w=1.))),
                 twist=NS(twist=NS(linear=vec,angular=vec)))
        self.put('odom', msg)
        self.clock.advance(1200)
        self.assertFalse(self.put('odom', msg))
        self.assertFalse(self.store.snapshot()['chassis']['chassis_odom_fresh'])
        self.store = WorldStateStore(clock_ns=self.clock.now, wall_clock=self.clock.wall,
                                     source_clock_domains={'odom': 'host_wall'})
        self.put('odom', msg)
        self.assertFalse(self.store.snapshot()['chassis']['chassis_odom_fresh'])
        msg.header.stamp.sec = int(self.clock.wall())
        self.put('odom', msg)
        self.assertTrue(self.store.snapshot()['chassis']['chassis_odom_fresh'])

    def test_explicit_depth_errors_override_numeric_values(self):
        point = dict(valid=True,frame_id='gemini_optical',x_m=2.,y_m=.1,z_m=4.)
        for metadata in ({'status':'unknown'}, {'reason':'invalid_depth'}, {'status':'out_of_range'}):
            spatial, depth = camera_point({**point, **metadata}, 'camera1')
            self.assertFalse(spatial['valid'])
            self.assertIsNone(depth['value'])
