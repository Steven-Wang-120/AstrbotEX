"""Real parent ledger + real segment writer + facade + fake native transport."""
import dataclasses
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from types import SimpleNamespace
from tests.test_b02_controlled_compose import ControlledCompositionFixture
from tests.test_ros2_command_clients import NativeGoal
from astrbot_ex.core.actions.segments import SQLiteSegmentStore, SegmentStoreFault
from astrbot_ex.core.environments.command_contract import CommandContractError, CommandContractSeams


class SegmentSendGateTest(ControlledCompositionFixture):
    def setUp(self):
        super().setUp()
        self.store=SQLiteSegmentStore(self.root/'execution/ros_action_goals.sqlite3')
        self.addCleanup(self.store.close)
        self.enable_test_segment_store()
        self.start_parent()
        self.auth=self.issue()
        self.req=self.request(self.auth)

    def test_trusted_task_reaches_record_and_database(self):
        self.assertEqual(self.auth.task_id,'task-1')
        self.submit(self.req)
        saved=self.store.get_segment(parent_command_id='parent-1',segment_id='seg-1').result(2)
        self.assertEqual(saved.record.task_id,'task-1')
        self.assertEqual(saved.record.owner_id,self.binding.owner)

    def test_same_segment_reuses_actual_operation_and_sends_once(self):
        first=self.submit(self.req)
        second=self.submit(self.req)
        self.assertIs(first.operation,second.operation)
        self.assertTrue(second.already_recorded)
        self.assertEqual(len(self.port.queue),1)
        self.port.flush_one()
        self.assertEqual(len(self.native_sent()),1)
        third=self.submit(self.req)
        self.assertIs(third.operation,first.operation)
        self.assertEqual(self.port.stats['tx_published'],1)

    def test_existing_without_live_operation_refuses_new_enqueue(self):
        first=self.submit(self.req)
        self.port.discard_queue()
        with self.assertRaises(CommandContractError) as caught: self.submit(self.req)
        self.assertEqual(caught.exception.code,'segment_reference_unavailable')
        self.assertEqual(len(self.port.queue),0)
        self.assert_no_native_goal()

    def test_duplicate_reference_cancels_original_accepted_handle(self):
        first=self.submit(self.req)
        second=self.submit(self.req)
        self.port.flush_one()
        sent=self.native_sent()[0]
        native=NativeGoal(sent.goal_id)
        sent.future.set_result(native)
        second.operation.cancel()
        self.environment.target_registry.drain(timeout=2)
        self.port.flush_one()
        self.assertEqual(native.cancel_calls,1)
        native.cancel_future.set_result(SimpleNamespace(goals_canceling=[SimpleNamespace(goal_id=sent.goal_id)]))
        self.assertEqual(len(self.native_sent()),1)
        self.assertFalse(first.physical_stop_confirmed)

    def _during_locked_database(self, callback):
        entered=threading.Event()
        original=self.store.record_intent
        def recording(record):
            future=original(record)
            self.last_future=future
            entered.set()
            return future
        self.store.record_intent=recording
        with closing(sqlite3.connect(self.store.path)) as conn:
            conn.execute('BEGIN IMMEDIATE')
            with ThreadPoolExecutor(max_workers=1) as workers:
                pending=workers.submit(self.submit,self.req)
                try:
                    self.assertTrue(entered.wait(1))
                    callback(pending)
                finally: conn.rollback()
                return pending

    def test_wait_is_outside_port_and_dispatcher_locks(self):
        def inspect(pending):
            self.assertFalse(pending.done())
            acquired=self.port.lock.acquire(timeout=.05)
            if acquired: self.port.lock.release()
            self.assertTrue(acquired,'writer wait held port lock')
            acquired=self.dispatcher._lock.acquire(timeout=.05)
            if acquired: self.dispatcher._lock.release()
            self.assertTrue(acquired,'writer wait held dispatcher lock')
        pending=self._during_locked_database(inspect)
        self.assertEqual(pending.result().goal_id,self.port.queue[0].message[0].goal_id)

    def test_rebind_while_committing_does_not_enqueue_or_send(self):
        def rebind(pending):
            with self.port.lock: self.port.renew_binding_generation()
        pending=self._during_locked_database(rebind)
        with self.assertRaises(CommandContractError): pending.result()
        self.assertEqual(len(self.port.queue),0)
        self.assert_no_native_goal()

    def test_wait_timeout_commit_later_retry_does_not_replay(self):
        self.facade.command_contract=dataclasses.replace(self.facade.command_contract,segment_store_timeout=.01)
        def timeout(pending):
            with self.assertRaises(CommandContractError) as caught: pending.result(1)
            self.assertEqual(caught.exception.code,'segment_store_write_failed')
            self.assertEqual(len(self.port.queue),0)
        self._during_locked_database(timeout)
        saved=self.last_future.result(2)
        self.assertEqual(saved.outcome,'created')
        with self.assertRaises(CommandContractError) as caught: self.submit(self.req)
        self.assertEqual(caught.exception.code,'segment_reference_unavailable')
        self.assert_no_native_goal()

    def test_writer_fault_after_queue_is_checked_inside_final_native_guard(self):
        self.submit(self.req)
        with closing(sqlite3.connect(self.store.path)) as conn,conn:
            conn.execute("CREATE TRIGGER fail_segment BEFORE INSERT ON segments BEGIN SELECT RAISE(ABORT,'real writer failure'); END")
        from tests.test_segment_store import intent
        with self.assertRaises(SegmentStoreFault): self.store.record_intent(intent('fault')).result(2)
        self.assertTrue(self.store.health.faulted)
        self.port.flush_one()
        self.assert_no_native_goal()

    def test_concurrent_duplicate_submissions_never_create_multiple_native_goals(self):
        barrier=threading.Barrier(8)
        def submit():
            barrier.wait(2)
            try: return self.submit(self.req)
            except CommandContractError as exc:
                # The original creator may not have published its operation yet.
                self.assertEqual(exc.code,'segment_reference_unavailable')
                return None
        with ThreadPoolExecutor(max_workers=8) as workers:
            refs=list(workers.map(lambda _:submit(),range(8)))
        successful=[ref for ref in refs if ref is not None]
        self.assertTrue(successful)
        self.assertEqual(len({ref.operation_id for ref in successful}),1)
        self.assertEqual(len(self.port.queue),1)
        self.port.flush_one()
        self.assertEqual(len(self.native_sent()),1)
