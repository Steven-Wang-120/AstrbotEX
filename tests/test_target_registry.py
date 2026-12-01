"""Real framework composition regressions for manager-owned original targets."""
import dataclasses
import threading
from types import SimpleNamespace
from tests.test_b02_controlled_compose import ControlledCompositionFixture
from tests.test_ros2_command_clients import NativeGoal
from astrbot_ex.core.actions.segments import SQLiteSegmentStore
from astrbot_ex.core.environments.command_contract import CommandContractError
from astrbot_ex.core.environments.ros2.adapter import _Lane


class TargetRegistryTest(ControlledCompositionFixture):
    def setUp(self):
        super().setUp()
        self.assertIsNotNone(getattr(self.environment,'target_registry',None),
                             'original targets must be owned by EnvironmentManager')
        self.targets=self.environment.target_registry
        self.store=SQLiteSegmentStore(self.root/'execution/ros_action_goals.sqlite3')
        self.addCleanup(self.store.close)
        self.enable_test_segment_store()
        self.environment.configure_controlled_recovery(self.store,self.ledger,self.dispatcher)
        self.start_parent()
        self.auth=self.issue()
        self.req=self.request(self.auth)

    def test_first_target_does_not_block_itself(self):
        ref=self.submit(self.req)
        target=self.targets.get(ref.parent_command_id,ref.segment_id,ref.goal_id)
        self.assertEqual(target.phase,'known_not_submitted')
        self.assertFalse(target.requires_reconciliation)
        self.port.flush_one()
        self.assertEqual(len(self.native_sent()),1)
        self.assertEqual(self.targets.get(ref.parent_command_id,ref.segment_id,ref.goal_id).phase,'submitted_active')

    def test_registry_capacity_refusal_happens_before_enqueue(self):
        self.targets._capacity=0
        with self.assertRaises(CommandContractError): self.submit(self.req)
        self.assertEqual(len(self.port.queue),0)
        self.assertEqual(len(self.port.operations),0)
        self.assert_no_native_goal()

    def test_unknown_ack_then_late_result_is_retained_and_persisted(self):
        ref=self.submit(self.req); self.port.flush_one()
        sent=self.native_sent()[0]
        self.port.declaration['response_timeout_sec']=0
        self.port.flush_one()
        self.assertEqual(ref.operation.state,'unknown')
        native=NativeGoal(sent.goal_id)
        sent.future.set_result(native)
        self.targets.tick()
        target=self.targets.get(ref.parent_command_id,ref.segment_id,ref.goal_id)
        self.assertTrue(target.requires_reconciliation)
        self.assertTrue(target.accepted)
        native.result_future.set_result(SimpleNamespace(status=4,result=SimpleNamespace(ok=True)))
        self.targets.tick(); self.environment.recovery.drain(timeout=2)
        self.targets.tick(); self.targets.tick(); self.targets.drain(timeout=2)
        target=self.targets.get(ref.parent_command_id,ref.segment_id,ref.goal_id)
        self.assertEqual(target.outcome,'succeeded')
        self.assertTrue(ref.accepted_by_server)
        self.assertTrue(ref.result().ok)
        self.assertEqual(ref.operation.state,'unknown')
        self.assertEqual(len(self.native_sent()),1)
        self.assertEqual(self.store.get_segment(parent_command_id='parent-1',segment_id='seg-1').result(2).outcome,'succeeded')

    def test_closed_port_history_blocks_recreated_port_on_same_trusted_resources(self):
        ref=self.submit(self.req); self.port.flush_one()
        old_native=self.port.native
        self.handle.close()
        target=self.targets.get(ref.parent_command_id,ref.segment_id,ref.goal_id)
        self.assertTrue(target.requires_reconciliation)
        self.assertTrue(self.targets.blocking_for(('arm_resource',)))
        self.assertFalse(self.targets.blocking_for(('unrelated_resource',)))
        self.handle=self.facade.action_client('arm'); self.port=self.handle._port
        fresh=self.request(self.issue(),segment_id='another')
        with self.assertRaises(CommandContractError): self.submit(fresh)
        self.assertEqual(len(self.port.queue),0)
        self.assertEqual(self.port.native.sent,[])
        self.assertEqual(len(old_native.sent),1)

    def test_late_ack_retains_original_result_after_query_budget_exhaustion_on_owning_lane(self):
        ref=self.submit(self.req);self.port.flush_one()
        sent=self.native_sent()[0]
        self.port.declaration['response_timeout_sec']=0
        self.port.flush_one()
        self.assertEqual(ref.operation.state,'unknown')
        key=(ref.parent_command_id,ref.segment_id,ref.goal_id)
        recovery=self.environment.recovery
        recovery._requests[(key,'query_result')]=dict(attempt=recovery.max_attempts,
            future=None,grant=None,deadline=0,next_at=0,transport=None)
        calls=[]
        current_lane=['sensor']
        class LateGoal(NativeGoal):
            def get_result_async(handle):
                calls.append(current_lane[0])
                return handle.result_future
        native=LateGoal(sent.goal_id)
        sent.future.set_result(native)
        self.targets.tick(lane='sensor')
        self.assertEqual(calls,[],'sensor lane must not consume a live action ACK')
        lane=self.port.declaration['execution_lane']
        self.assertNotEqual(lane,'sensor')
        current_lane[0]=lane
        self.targets.tick(lane=lane)
        self.assertEqual(calls,[lane],'late accepted handle must retain a result stream independently of old query retries')
        native.result_future.set_result(SimpleNamespace(status=4,result=SimpleNamespace(ok=True)))
        self.targets.tick(lane=lane);self.targets.drain(timeout=2)
        self.assertEqual(self.store.get_segment(parent_command_id='parent-1',segment_id='seg-1').result(2).outcome,'succeeded')
        self.assertEqual(ref.operation.state,'unknown')
        self.assertTrue(self.targets.get(*key).requires_reconciliation)
        self.assertEqual(self.ledger.get('parent-1').result(2).held_resources,('arm_resource',))
        self.assertEqual(len(self.native_sent()),1)

    def test_cancel_before_submission_is_not_a_cross_binding_unknown_barrier(self):
        ref=self.submit(self.req)
        ref.operation.cancel()
        target=self.targets.get(ref.parent_command_id,ref.segment_id,ref.goal_id)
        self.assertEqual(target.phase,'known_not_submitted')
        self.assertFalse(target.requires_reconciliation)
        self.assertFalse(self.targets.blocking_for(('arm_resource',)))
        another=self.submit(self.request(self.auth,segment_id='next'))
        self.assertEqual(another.state,'queued')
        self.assert_no_native_goal()

    def test_another_port_becoming_unknown_blocks_already_queued_native_send(self):
        first=self.submit(self.req)
        other=self.request(self.issue(port_id='arm_b'),segment_id='other',port=False)
        second=self.other_handle.send_controlled_goal(other)
        self.port.flush_one()
        self.port.declaration['response_timeout_sec']=0
        self.port.flush_one()
        self.assertEqual(first.operation.state,'unknown')
        self.other_port.flush_one()
        self.assertEqual(self.other_port.native.sent,[])
        self.assertEqual(second.operation.state,'rejected')


class LaneDriveTest(__import__('unittest').TestCase):
    def test_existing_lane_ticks_registry_even_without_any_port(self):
        lane=_Lane.__new__(_Lane)
        lane.lock=threading.RLock(); lane.stop=threading.Event(); lane.ports={}
        calls=[]
        def spin_once(**kwargs): lane.stop.set()
        lane.executor=SimpleNamespace(spin_once=spin_once)
        lane.failure=lambda reason:self.fail(reason)
        lane.recovery_tick=lambda:calls.append('tick')
        lane.run()
        self.assertEqual(calls,['tick'])
