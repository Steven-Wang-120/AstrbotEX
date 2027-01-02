import dataclasses
import threading
import unittest
from types import SimpleNamespace
from tests import test_ros2_recovery_transport as sdk
from astrbot_ex.core.environments import recovery
from astrbot_ex.core.environments.target_registry import TargetRegistry


class RecoveryCoordinatorTest(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(getattr(recovery,'RecoveryCoordinator',None),
                             'durable original-target recovery must be wired through a framework coordinator')
        self.sdk=sdk.NativeRecoveryTransportTest(); self.sdk.setUp(); self.addCleanup(self.sdk.doCleanups)
        self.fixture=self.sdk.base.fixture
        self.store,self.ledger=self.fixture.store,self.fixture.ledger
        self.gate=[True]; self.clock=[1000]
        self.targets=TargetRegistry(SimpleNamespace())
        self.addCleanup(self.targets.close)
        self.coordinator=recovery.RecoveryCoordinator(
            self.targets,self.store,self.ledger,transport_provider=lambda record,**kwargs:self.sdk.transport,
            close_motion_gate=lambda:self.gate.__setitem__(0,False),clock_ns=lambda:self.clock[0],
            attempt_timeout_sec=.1,retry_backoff_sec=0,max_attempts=2)
        self.addCleanup(self.coordinator.close)

    def recover(self): return self.coordinator.recover_async().result(3)

    def pump(self):
        self.targets.tick()
        self.coordinator.tick()
        self.coordinator.drain(timeout=2)
        self.coordinator.tick()

    def current(self): return self.targets.snapshots()[0]

    def _normal_result(self, *, change=None, include_ref=True, parent_status='succeeded'):
        from astrbot_ex.core.actions.snapshots import SnapshotTargetRef, freeze_terminal_facts

        r = self.fixture.record
        when = r.recorded_monotonic_ns + 1
        self.store.record_outcome(parent_command_id=r.parent_command_id, segment_id=r.segment_id,
                                  outcome='succeeded', reason='result', expected_revision=0,
                                  at_monotonic_ns=when).result(2)
        target = SnapshotTargetRef(r.segment_id, r.goal_id, r.owner_id, r.owner_generation,
                                   r.task_id, 'succeeded', False)
        if change:
            target = dataclasses.replace(target, **change)
        facts = freeze_terminal_facts(None, now_ns=when + 1,
                                      target_refs=(target,) if include_ref else ())
        self.ledger.report('parent', self.fixture.binding, 'accepted').result(2)
        self.ledger.report('parent', self.fixture.binding, parent_status, snapshot=facts).result(2)

    def test_completed_goal_gets_one_scoped_audit_without_replay_or_opening_gate(self):
        self._normal_result()
        self.assertTrue(self.recover().complete)
        saved = self.fixture.current()
        self.assertEqual(saved.recovery_disposition, 'confirmed_terminal')
        self.assertEqual(saved.disposition_evidence_ref, 'outcome:1')
        self.assertEqual(saved.last_review.source, 'framework:control_node_terminal')
        self.assertEqual(saved.revision, 2)
        self.assertFalse(self.store.health.blocked)
        self.assertFalse(self.current().requires_reconciliation)
        self.assertTrue(self.recover().complete)
        self.assertEqual(self.fixture.current(), saved)
        self.assertFalse(self.gate[0])
        self.assertTrue(all(not c.sent for c in self.sdk.node.clients.values()))

    def _assert_unconfirmed(self):
        before = self.fixture.current()
        self.assertFalse(self.recover().complete)
        self.assertTrue(self.store.health.blocked)
        self.assertFalse(self.gate[0])
        self.assertTrue(self.current().requires_reconciliation)
        self.assertEqual(self.fixture.current(), before)

    def test_completed_parent_without_original_target_remains_blocked(self):
        self._normal_result(include_ref=False)
        self._assert_unconfirmed()

    def test_completed_parent_for_another_uuid_remains_blocked(self):
        self._normal_result(change={'goal_id': 'a-different-target'})
        self._assert_unconfirmed()

    def test_target_requiring_reconciliation_remains_blocked(self):
        self._normal_result(change={'requires_reconciliation': True})
        self._assert_unconfirmed()

    def test_unknown_parent_does_not_certify_segment(self):
        self._normal_result(parent_status='unknown')
        self._assert_unconfirmed()

    def test_conflicting_result_before_first_recovery_is_not_auto_confirmed(self):
        self._normal_result()
        with self.assertRaises(ValueError):
            self.store.record_outcome(parent_command_id='parent', segment_id='s', outcome='aborted',
                                      reason='conflicting', expected_revision=1, at_monotonic_ns=10).result(2)
        self._assert_unconfirmed()

    def test_unresolved_original_is_scanned_without_send_or_fake_handle(self):
        status=self.recover()
        self.assertFalse(status.complete)
        self.assertFalse(self.gate[0])
        self.assertTrue(self.store.health.blocked)
        self.assertTrue(self.current().requires_reconciliation)
        self.assertEqual(self.current().goal_id,self.fixture.record.goal_id)
        self.assertTrue(all(not client.sent for client in self.sdk.node.clients.values()))

    def test_committed_stop_with_lost_result_finishes_review_with_gate_still_closed(self):
        self.fixture.proof()
        self.fixture.confirm()
        status=self.recover()
        self.assertTrue(status.complete)
        self.assertFalse(self.gate[0])
        self.assertFalse(self.store.health.blocked)
        self.assertFalse(self.current().requires_reconciliation)
        self.assertEqual(self.fixture.current().review_state,'pending')

    def test_manual_void_and_parent_terminal_do_not_finish_recovery(self):
        self.ledger.report('parent',self.fixture.binding,'unknown').result(2)
        self.store.record_void(parent_command_id='parent',segment_id='s',reason='operator retired',
                               expected_revision=0,at_monotonic_ns=1).result(2)
        self.assertFalse(self.recover().complete)
        self.assertTrue(self.store.health.blocked)

    def test_cancel_ack_keeps_result_tracking_and_unknown_restriction(self):
        self.recover()
        target=self.current()
        self.targets.request_cancel((target.parent_command_id,target.segment_id,target.goal_id))
        self.pump()
        client=self.sdk.node.clients[self.fixture.record.endpoint_topic+'/_action/cancel_goal']
        self.assertEqual(len(client.sent),1)
        client.futures[0].set_result(SimpleNamespace(return_code=0,goals_canceling=[
            SimpleNamespace(goal_id=client.sent[0].goal_info.goal_id)]))
        self.targets.tick()
        self.assertEqual(self.current().cancel_state,'accepted')
        self.assertTrue(self.current().requires_reconciliation)
        self.targets.request_cancel((target.parent_command_id,target.segment_id,target.goal_id))
        self.pump()
        self.assertEqual(len(client.sent),1,'repeating cancel after ACK must not issue another request')
        result=self.sdk.node.clients[self.fixture.record.endpoint_topic+'/_action/get_result']
        self.assertEqual(len(result.sent),1)
        result.futures[0].set_result(SimpleNamespace(status=4,result=SimpleNamespace(ok=True)))
        self.targets.tick(); self.targets.drain(timeout=2)
        self.assertEqual(self.current().outcome,'succeeded')
        self.assertTrue(self.current().requires_reconciliation)

    def test_cancel_timeout_retry_is_bounded_and_old_ack_does_not_replace_new_attempt(self):
        self.recover(); target=self.current()
        self.targets.request_cancel((target.parent_command_id,target.segment_id,target.goal_id))
        self.pump()
        client=self.sdk.node.clients[self.fixture.record.endpoint_topic+'/_action/cancel_goal']
        self.clock[0]+=200_000_000; self.pump()
        self.assertEqual(len(client.sent),2)
        client.futures[0].set_result(SimpleNamespace(return_code=0,goals_canceling=[
            SimpleNamespace(goal_id=client.sent[0].goal_info.goal_id)]))
        self.targets.tick()
        self.assertEqual(self.current().cancel_state,'requested')
        self.clock[0]+=200_000_000; self.pump()
        self.clock[0]+=200_000_000; self.pump()
        self.assertEqual(len(client.sent),2)
        self.assertTrue(self.current().requires_reconciliation)
        self.coordinator.drain(timeout=2)
        self.assertEqual(self.fixture.current().attempt_seq,2)
        self.assertEqual(self.fixture.current().last_attempt,'cancel')

    def test_native_cancel_send_exception_also_consumes_retry_budget(self):
        self.recover(); target=self.current()
        client=self.sdk.node.clients[self.fixture.record.endpoint_topic+'/_action/cancel_goal']
        def fail(request):
            client.sent.append(request)
            raise RuntimeError('network write may have entered')
        client.call_async=fail
        self.targets.request_cancel((target.parent_command_id,target.segment_id,target.goal_id))
        for _ in range(5):
            self.pump(); self.clock[0]+=200_000_000
        self.assertEqual(len(client.sent),2)
        self.assertTrue(self.current().requires_reconciliation)

    def test_terminal_disposition_can_be_revalidated_after_audit_revision_changed(self):
        self.store.record_outcome(parent_command_id='parent',segment_id='s',outcome='succeeded',reason='result',
                                   expected_revision=0,at_monotonic_ns=1).result(2)
        saved=self.fixture.confirm('control_node_terminal','outcome:1','confirmed_terminal')
        self.assertEqual(saved.revision,2)
        self.assertTrue(self.recover().complete)
        self.assertFalse(self.gate[0])

    def test_later_conflicting_result_is_not_hidden_by_a_manual_review(self):
        self.store.record_outcome(parent_command_id='parent',segment_id='s',outcome='succeeded',reason='result',
                                   expected_revision=0,at_monotonic_ns=1).result(2)
        self.fixture.confirm('control_node_terminal','outcome:1','confirmed_terminal')
        with self.assertRaises(ValueError):
            self.store.record_outcome(parent_command_id='parent',segment_id='s',outcome='aborted',reason='contradiction',
                                       expected_revision=2,at_monotonic_ns=2).result(2)
        self.store.record_review(parent_command_id='parent',segment_id='s',goal_id=self.fixture.record.goal_id,
                                 verdict='checked',basis='operator reviewed',operator='operator',source='manual',
                                 expected_revision=3,at_monotonic_ns=3).result(2)
        self.assertFalse(self.recover().complete)
        self.assertTrue(self.store.health.blocked)

    def test_all_state_scan_covers_more_than_two_pages_without_replaying(self):
        from astrbot_ex.core.environments.command_contract import derive_goal_id
        for index in range(252):
            segment='extra-'+str(index)
            record=dataclasses.replace(self.fixture.record,segment_id=segment,goal_id=derive_goal_id('parent',segment))
            self.store.record_intent(record).result(2)
        status=self.recover()
        self.assertEqual(status.scanned,253)
        self.assertFalse(status.complete)
        self.assertEqual(len(self.targets.snapshots()),253)
        self.assertTrue(all(not client.sent for client in self.sdk.node.clients.values()))

    def test_version_change_after_evidence_scan_refuses_recovery_completion(self):
        self.fixture.proof(); self.fixture.confirm()
        finish=self.store._finish_recovery
        def change_version(**kwargs):
            saved=self.fixture.current()
            self.store.record_attempt(parent_command_id='parent',segment_id='s',kind='cancel',
                                       expected_revision=saved.revision,at_monotonic_ns=8).result(2)
            return finish(**kwargs)
        self.store._finish_recovery=change_version
        status=self.recover()
        self.assertFalse(status.complete)
        self.assertIn('changed during recovery scan',status.reason)
        self.assertTrue(self.store.health.blocked)

    def test_older_query_contradiction_is_audited_without_overwriting_newer_result(self):
        self.recover(); self.pump()
        client=self.sdk.node.clients[self.fixture.record.endpoint_topic+'/_action/get_result']
        self.clock[0]+=200_000_000; self.pump()
        self.assertEqual(len(client.futures),2)
        client.futures[1].set_result(SimpleNamespace(status=4,result=SimpleNamespace(ok=True)))
        self.targets.tick(); self.targets.drain(timeout=2)
        client.futures[0].set_result(SimpleNamespace(status=6,result=SimpleNamespace(ok=False)))
        self.targets.tick(); self.targets.drain(timeout=2)
        saved=self.fixture.current()
        self.assertEqual(saved.outcome,'succeeded')
        self.assertEqual(saved.last_review.verdict,'conflicting_outcome')
        self.assertIn('aborted',saved.last_review.basis)
        self.assertTrue(self.current().requires_reconciliation)

    def test_shutdown_interrupts_a_running_multi_record_scan(self):
        from astrbot_ex.core.environments.command_contract import derive_goal_id
        for segment in ('second','third'):
            self.store.record_intent(dataclasses.replace(self.fixture.record,segment_id=segment,
                                      goal_id=derive_goal_id('parent',segment))).result(2)
        entered=threading.Event(); release=threading.Event(); shutting_down=threading.Event()
        original_get=self.ledger.get; calls=[]
        def get(parent):
            calls.append(parent); entered.set(); release.wait(2)
            return original_get(parent)
        self.ledger.get=get
        original_shutdown=self.coordinator._pool.shutdown
        def shutdown(*args,**kwargs):
            shutting_down.set()
            return original_shutdown(*args,**kwargs)
        self.coordinator._pool.shutdown=shutdown
        future=self.coordinator.recover_async()
        self.assertTrue(entered.wait(1))
        thread=threading.Thread(target=self.coordinator.close)
        thread.start()
        try:
            self.assertTrue(shutting_down.wait(1))
            release.set(); thread.join(3)
            self.assertFalse(thread.is_alive())
            self.assertEqual(len(calls),1)
            self.assertFalse(future.result(1).complete)
        finally:
            release.set(); thread.join(3)


if __name__=='__main__': unittest.main()
