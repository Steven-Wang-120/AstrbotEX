import unittest
from types import SimpleNamespace
from unittest.mock import patch
from tests import test_target_registry as framework
from tests import test_ros2_recovery_transport as sdk
from tests.test_ros2_command_clients import NativeGoal
from astrbot_ex.core.environments.ros2.adapter import Ros2EnvironmentAdapter


class RuntimeRecoveryWiringTest(framework.TargetRegistryTest):
    def test_unknown_live_goal_cancel_works_with_motion_gate_and_accepting_false(self):
        self.assertTrue(hasattr(self.environment,'configure_controlled_recovery'))
        self.environment.configure_controlled_recovery(self.store,self.ledger,self.dispatcher)
        ref=self.submit(self.req); self.port.flush_one()
        sent=self.native_sent()[0]; native=NativeGoal(sent.goal_id)
        sent.future.set_result(native)
        self.port.declaration['response_timeout_sec']=0
        self.port.flush_one()
        self.dispatcher.set_gate(False); self.environment.accepting=False
        ref.operation.cancel()
        self.targets.tick(); self.environment.recovery.drain(timeout=2); self.targets.tick()
        self.assertEqual(native.cancel_calls,1)
        self.assertEqual(len(self.native_sent()),1)
        self.assertTrue(self.targets.get(ref.parent_command_id,ref.segment_id,ref.goal_id).requires_reconciliation)
        native.cancel_future.set_result(SimpleNamespace(return_code=0,goals_canceling=[SimpleNamespace(goal_id=sent.goal_id)]))
        self.targets.tick()
        self.assertEqual(ref.operation.cancel_state,'accepted')

    def test_business_deadline_reports_parent_without_waiting_for_future_ack_or_sensors(self):
        ref=self.submit(self.req); self.port.flush_one()
        sent=self.native_sent()[0]
        self.targets.clock_ns=lambda:self.req.deadline.monotonic_ns+1
        self.targets.tick(); self.environment.recovery.drain(timeout=2)
        parent=self.ledger.get('parent-1').result(2)
        self.assertEqual(parent.status,'timed_out')
        self.assertEqual(parent.held_resources,('arm_resource',))
        self.assertEqual(ref.operation.state,'unknown')
        native=NativeGoal(sent.goal_id); sent.future.set_result(native)
        self.targets.tick(); self.environment.recovery.drain(timeout=2); self.targets.tick()
        native.result_future.set_result(SimpleNamespace(status=4,result=SimpleNamespace(ok=True)))
        self.targets.tick(); self.environment.recovery.drain(timeout=2)
        self.targets.tick(); self.targets.drain(timeout=2)
        self.assertEqual(self.ledger.get('parent-1').result(2).status,'timed_out')
        self.assertEqual(len(self.native_sent()),1)

    def test_deadline_before_send_removes_queue_and_has_no_unknown_motion_barrier(self):
        ref=self.submit(self.req)
        self.targets.clock_ns=lambda:self.req.deadline.monotonic_ns+1
        self.targets.tick(); self.environment.recovery.drain(timeout=2)
        self.assertEqual(len(self.port.queue),0)
        self.assert_no_native_goal()
        self.assertFalse(self.targets.get(ref.parent_command_id,ref.segment_id,ref.goal_id).requires_reconciliation)
        self.assertEqual(self.ledger.get('parent-1').result(2).status,'timed_out')

    def test_sensor_tick_does_not_invalidate_live_handle_grant_owned_by_another_lane(self):
        ref=self.submit(self.req); self.port.flush_one()
        sent=self.native_sent()[0]; native=NativeGoal(sent.goal_id)
        sent.future.set_result(native)
        self.port.declaration['response_timeout_sec']=0; self.port.flush_one()
        ref.operation.cancel()
        lane=self.port.declaration['execution_lane']
        self.assertNotEqual(lane,'sensor')
        for _ in range(3):
            self.targets.tick(lane=lane)
            self.environment.recovery.drain(timeout=2)
            self.targets.tick(lane='sensor')
            self.targets.tick(lane=lane)
        self.assertEqual(native.cancel_calls,1)


class AdapterRecoveryFactoryTest(unittest.TestCase):
    def test_recovery_clients_share_existing_root_node_and_close_invalidates_grants(self):
        self.assertTrue(hasattr(Ros2EnvironmentAdapter,'prepare_recovery_transport'))
        fixture=sdk.NativeRecoveryTransportTest(); fixture.setUp(); self.addCleanup(fixture.doCleanups)
        adapter=Ros2EnvironmentAdapter()
        adapter._node=fixture.node
        adapter._node.destroy_node=lambda:None
        adapter._context=SimpleNamespace(ok=lambda:False)
        adapter.set_recovery_context(fixture.base.segment.record.deadline_session_id,
                                     fixture.base.segment.record.environment_generation)
        action=SimpleNamespace(Impl=SimpleNamespace(GetResultService=SimpleNamespace(Request=sdk.ResultRequest)))
        with patch('astrbot_ex.core.environments.ros2.adapter.load_interface',return_value=action):
            transport=adapter.prepare_recovery_transport(fixture.base.segment.record)
            self.assertIs(transport,adapter.prepare_recovery_transport(fixture.base.segment.record))
        fixture.base.transport=transport
        grant=fixture.base.issue('query_result')
        transport.query_result(grant,fixture.base.service)
        adapter.close()
        with self.assertRaises(PermissionError): transport.query_result(grant,fixture.base.service)

    def test_different_ex_ros_context_is_not_assumed_to_be_the_original_controller(self):
        fixture=sdk.NativeRecoveryTransportTest(); fixture.setUp(); self.addCleanup(fixture.doCleanups)
        adapter=Ros2EnvironmentAdapter()
        adapter._node=fixture.node; adapter._node.destroy_node=lambda:None
        adapter._context=SimpleNamespace(ok=lambda:False)
        adapter.set_recovery_context('different-session',99)
        action=SimpleNamespace(Impl=SimpleNamespace(GetResultService=SimpleNamespace(Request=sdk.ResultRequest)))
        try:
            with patch('astrbot_ex.core.environments.ros2.adapter.load_interface',return_value=action):
                self.assertIsNone(adapter.prepare_recovery_transport(fixture.base.segment.record))
        finally: adapter.close()
