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
        self.assertEqual(self.targets.snapshots(), ())  # settled targets are not restored
        self.assertEqual(status.scanned,0)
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
            # A conflicting late result can make a settled segment current again during the scan.
            def contradict(conn):
                conn.execute("UPDATE segments SET settled=0 WHERE parent_id='parent' AND segment_id='s'")
            self.store._submit(contradict).result(2)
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
