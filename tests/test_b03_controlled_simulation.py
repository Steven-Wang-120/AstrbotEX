"""Real EX admission + SQLite intent + original-target recovery, fake wire only."""
from concurrent.futures import Future
import threading
from types import SimpleNamespace
from unittest.mock import patch

from astrbot_ex.core.actions.segments import SQLiteSegmentStore
from astrbot_ex.core.environments.command_contract import CommandContractError
from tests.test_b02_controlled_compose import ControlledCompositionFixture
from tests.b03_simulation import fake_action_server as fake


class ControlledSimulationTest(ControlledCompositionFixture):
    def setUp(self):
        super().setUp()
        self.server = fake.FakeActionServer()
        self.addCleanup(self.server.close)
        self.port.native = self.server.client(name='controlled-arm')
        self.store = SQLiteSegmentStore(self.root / 'execution/ros_action_goals.sqlite3')
        self.addCleanup(self.store.close)
        self.enable_test_segment_store()
        self.targets = self.environment.target_registry
        self.environment.configure_controlled_recovery(self.store, self.ledger, self.dispatcher)
        self.start_parent()
        self.auth = self.issue()
        self.req = self.request(self.auth)

    def saved(self):
        return self.store.get_segment(parent_command_id='parent-1', segment_id='seg-1').result(2)

    def send(self, scenario=fake.Scenario.ACCEPT):
        self.server.script_next(scenario)
        ref = self.submit(self.req)
        self.port.flush_one()
        self.assertEqual(len(self.server.facts.sends), 1)
        self.assertEqual(self.server.facts.sends[0].goal_uuid_hex, ref.goal_id)
        return ref

    def pump(self):
        self.targets.tick()
        self.environment.recovery.drain(timeout=2)
        self.targets.tick()
        self.targets.drain(timeout=2)

    def expire(self):
        self.port.declaration['response_timeout_sec'] = 0
        self.port.flush_one()

    def assert_unknown_retained(self, ref):
        self.assertEqual(ref.operation.state, 'unknown')
        self.assertFalse(ref.physical_stop_confirmed)
        self.assertTrue(self.targets.get(ref.parent_command_id, ref.segment_id, ref.goal_id).requires_reconciliation)
        self.assertEqual(self.ledger.get('parent-1').result(2).held_resources, ('arm_resource',))
        with self.assertRaises(CommandContractError):
            self.submit(self.request(self.auth, segment_id='new-motion'))
        self.assertEqual(len(self.server.facts.sends), 1)

    def test_commit_precedes_native_and_fixed_payload_is_not_mutated(self):
        ref = self.submit(self.req)
        self.assertIsNotNone(self.saved())
        self.assertEqual(len(self.server.facts.sends), 0)
        self.req.goal.positions[0] = 99
        self.port.flush_one()
        self.assertEqual(self.server.facts.sends[0].payload['positions'], [0.1, 0.2, 0.3])
        self.assertEqual(self.server.facts.sends[0].goal_uuid_hex, self.saved().record.goal_id)
        self.assertEqual(self.saved().record.goal_id, ref.goal_id)

    def test_real_writer_failure_has_zero_native_writes(self):
        self.store.close()
        with self.assertRaises(CommandContractError): self.submit(self.req)
        self.assertEqual(len(self.server.facts.sends), 0)
        self.assertEqual(len(self.port.queue), 0)

    def test_duplicate_segment_reuses_original_operation_and_wire_count(self):
        first = self.submit(self.req)
        self.assertIs(self.submit(self.req).operation, first.operation)
        self.port.flush_one()
        self.assertIs(self.submit(self.req).operation, first.operation)
        self.assertEqual(len(self.server.facts.sends), 1)

    def test_rejection_is_durably_correlated_without_claiming_parent_success(self):
        ref = self.send(fake.Scenario.REJECT)
        self.server.advance()
        self.pump()
        self.assertEqual(self.saved().outcome, 'rejected')
        self.assertEqual(ref.operation.state, 'rejected')
        self.assertEqual(self.ledger.get('parent-1').result(2).status, 'accepted')

    def test_foreign_ack_cannot_become_original_goal(self):
        ref = self.send(fake.Scenario.MISMATCH_ACK)
        self.server.advance()
        self.pump()
        self.assert_unknown_retained(ref)
        self.assertFalse(ref.accepted_by_server)

    def test_late_accept_and_result_are_preserved_after_public_timeout(self):
        ref = self.send(fake.Scenario.DELAYED_ACCEPT)
        self.expire()
        self.server.advance(3)
        self.pump()
        self.assertTrue(ref.accepted_by_server)
        self.server.resolve_result(ref.goal_id, status=4, result=SimpleNamespace(ok=True), late=True)
        self.pump()
        self.assertEqual(self.saved().outcome, 'succeeded')
        self.assertTrue(ref.result().ok)
        self.assert_unknown_retained(ref)

    def test_cancel_ack_with_missing_result_keeps_original_and_resources(self):
        ref = self.send(fake.Scenario.DROP_RESULT)
        self.server.advance()
        self.expire()
        self.dispatcher.set_gate(False)
        self.environment.accepting = False
        self.assertTrue(ref.operation.cancel().accepted)
        self.pump()
        self.server.advance()
        self.pump()
        self.assertEqual(self.targets.get(ref.parent_command_id, ref.segment_id, ref.goal_id).cancel_state, 'accepted')
        self.assertEqual(self.server.facts.cancels[0].goal_uuid_hex, ref.goal_id)
        self.assert_unknown_retained(ref)

    def test_failed_cancel_retries_same_goal_with_bounded_budget(self):
        ref = self.send(fake.Scenario.CANCEL_FAIL)
        self.server.advance()
        self.expire()
        recovery = self.environment.recovery
        recovery.backoff_ns = 0
        recovery.max_attempts = 2
        ref.operation.cancel()
        for _ in range(6):
            self.pump()
            self.server.advance()
        self.pump()
        self.assertEqual(len(self.server.facts.cancels), 2)
        self.assertTrue(all(row.goal_uuid_hex == ref.goal_id for row in self.server.facts.cancels))
        self.assertEqual(self.saved().attempt_seq, 2)
        self.assert_unknown_retained(ref)

    def test_recovery_cancel_intent_is_committed_before_wire_entry(self):
        ref = self.send()
        self.server.advance()
        self.expire()
        original = self.server._cancel_goal
        seen = []
        def cancel(session):
            saved = self.saved()
            seen.append((saved.last_attempt, saved.attempt_seq))
            return original(session)
        with patch.object(self.server, '_cancel_goal', side_effect=cancel):
            ref.operation.cancel()
            self.pump()
        self.assertEqual(seen, [('cancel', 1)])

    def test_cancel_audit_write_failure_prevents_native_cancellation(self):
        ref = self.send()
        self.server.advance()
        self.expire()
        failed = Future()
        failed.set_exception(RuntimeError('cancel intent commit failed'))
        with patch.object(self.store, 'record_attempt', return_value=failed):
            ref.operation.cancel()
            self.pump()
            self.pump()
        self.assertEqual(len(self.server.facts.cancels), 0)
        target = self.targets.get(ref.parent_command_id, ref.segment_id, ref.goal_id)
        self.assertIn('cancel audit failed', target.persistence_error)
        self.assert_unknown_retained(ref)

    def test_normal_cancel_waits_for_sql_receipt_without_blocking_the_lane(self):
        ref = self.send()
        self.server.advance()
        self.pump()
        entered, release = threading.Event(), threading.Event()
        hold = self.store._submit(lambda conn: (entered.set(), release.wait(3)))
        self.assertTrue(entered.wait(1))
        try:
            ref.operation.cancel()
            self.port.flush_one()
            self.assertEqual(len(self.server.facts.cancels), 0)
        finally:
            release.set()
            hold.result(2)
            self.targets.drain(timeout=2)
        self.assertEqual(self.saved().last_attempt, 'cancel')
        self.port.flush_one()
        self.assertEqual(len(self.server.facts.cancels), 1)

    def test_normal_cancel_commit_failure_keeps_original_and_sends_no_cancel(self):
        ref = self.send()
        self.server.advance()
        self.pump()
        failed = Future()
        failed.set_exception(RuntimeError('normal cancel commit failed'))
        with patch.object(self.store, 'record_attempt', return_value=failed):
            ref.operation.cancel()
            self.targets.drain(timeout=2)
            self.port.flush_one()
        self.assertEqual(len(self.server.facts.cancels), 0)
        self.assertEqual(ref.operation.cancel_state, 'unknown')
        self.assertTrue(self.targets.get(ref.parent_command_id, ref.segment_id, ref.goal_id).requires_reconciliation)
        self.assertEqual(self.ledger.get('parent-1').result(2).held_resources, ('arm_resource',))

    def test_disconnect_reconnect_tracks_original_without_replaying(self):
        ref = self.send()
        self.server.advance()
        self.server.disconnect()
        self.expire()
        self.server.reconnect()
        self.pump()
        delivered = self.server.resolve_result(ref.goal_id, status=4, result=SimpleNamespace(ok=True), late=True)
        self.pump()
        # reconnect() restores readiness for new internal RPCs; it deliberately
        # cannot resurrect the old session's lost result channel.
        self.assertFalse(delivered)
        self.assertEqual(self.saved().outcome, 'unknown')
        self.assert_unknown_retained(ref)

    def test_recreated_port_keeps_history_and_old_result_correlation(self):
        ref = self.send()
        self.server.advance()
        self.handle.close()
        self.handle = self.facade.action_client('arm')
        self.port = self.handle._port
        self.server.resolve_result(ref.goal_id, status=4, result=SimpleNamespace(ok=True))
        self.pump()
        self.assertEqual(self.saved().outcome, 'succeeded')
        self.assertTrue(ref.result().ok)
        self.assert_unknown_retained(ref)

    def test_native_exception_after_entry_does_not_justify_replay(self):
        ref = self.send(fake.Scenario.SEND_FAILURE)
        self.pump()
        self.assert_unknown_retained(ref)
