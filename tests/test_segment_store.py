"""Real SQLite behavior: durable identity, paging, CAS, audit and writer faults."""
from contextlib import closing
import dataclasses
import importlib.util
import json
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tests.test_segment_contract_v2 import ContractV2Case
from astrbot_ex.core.environments.command_contract import derive_goal_id


def intent(segment='s', parent='parent'):
    fixture = ContractV2Case()
    fixture.setUp()
    return dataclasses.replace(fixture.validated().record, parent_command_id=parent,
                               segment_id=segment, goal_id=derive_goal_id(parent, segment))


class SegmentStoreTest(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('astrbot_ex.core.actions.segments'),
                             'durable segment store is not implemented')
        from astrbot_ex.core.actions import segments
        self.m = segments
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)/'execution/ros_action_goals.sqlite3'
        self.store = segments.SQLiteSegmentStore(self.path)
        self.addCleanup(self.store.close)

    def read(self, segment='s', parent='parent'):
        return self.store.get_segment(parent_command_id=parent, segment_id=segment).result(2)

    def test_commit_reopen_and_full_original_identity(self):
        record = intent()
        self.assertEqual(self.store.record_intent(record).result(2).outcome, 'created')
        saved = self.read()
        self.assertEqual(saved.record, record)
        self.store.close()
        self.store = self.m.SQLiteSegmentStore(self.path)
        self.addCleanup(self.store.close)
        self.assertEqual(self.read(), saved)
        with closing(sqlite3.connect(self.path)) as conn, conn:
            self.assertEqual(conn.execute('PRAGMA journal_mode').fetchone()[0], 'wal')

    def test_concurrent_same_segment_has_one_creation(self):
        record = intent()
        with ThreadPoolExecutor(max_workers=8) as workers:
            answers = list(workers.map(lambda _: self.store.record_intent(record).result(2), range(24)))
        self.assertEqual([r.outcome for r in answers].count('created'), 1)
        self.assertEqual([r.outcome for r in answers].count('existing'), 23)

    def test_all_immutable_fields_conflict_and_timestamp_does_not(self):
        record = intent()
        self.store.record_intent(record).result(2)
        for field, value in [('task_id','different-task'), ('owner_generation',42),
                             ('endpoint_topic','/other'), ('binding_generation',21),
                             ('deadline_monotonic_ns',42), ('deadline_session_id','other')]:
            with self.subTest(field=field):
                decision = self.store.record_intent(dataclasses.replace(record, **{field:value})).result(2)
                self.assertEqual(decision.outcome, 'conflict')
                self.assertEqual(self.read().record, record)
        again = dataclasses.replace(record, recorded_monotonic_ns=record.recorded_monotonic_ns+9)
        self.assertEqual(self.store.record_intent(again).result(2).outcome, 'existing')

    def test_goal_uuid_cannot_be_owned_by_another_segment(self):
        first = intent()
        self.store.record_intent(first).result(2)
        second = dataclasses.replace(first, segment_id='other')
        with self.assertRaises(ValueError):
            self.store.record_intent(second).result(2)
        self.assertIsNone(self.read('other'))

    def test_hash_text_mismatch_is_not_written(self):
        bad = dataclasses.replace(intent(), canonical_payload_json='{}')
        with self.assertRaises(ValueError):
            self.store.record_intent(bad).result(2)
        self.assertIsNone(self.read())

    def test_paging_with_inter_page_insert_and_state_change(self):
        for i in range(253):
            self.store.record_intent(intent(f's{i:03}')).result(2)
        page = self.store.list_all(limit=100).result(2)
        self.assertEqual(len(page.items),100)
        self.store.record_intent(intent('a-new')).result(2)
        self.store.record_outcome(parent_command_id='parent', segment_id='s120',
                                  outcome='succeeded', reason='original result',
                                  expected_revision=0, at_monotonic_ns=1).result(2)
        items=list(page.items)
        while page.next_cursor is not None:
            page=self.store.list_all(limit=100,cursor=page.next_cursor).result(2)
            items.extend(page.items)
        self.assertEqual(len(items),253)
        self.assertEqual(len({x.record.goal_id for x in items}),253)
        self.assertEqual(next(x for x in items if x.record.segment_id=='s120').review_state,'resolved')
        self.assertEqual(len(self.store.list_pending(limit=1000).result(2).items),253)
        self.assertEqual(len(self.store.list_all(limit=1000).result(2).items),254)

    def test_cursor_scope_cannot_cross_query_or_parent(self):
        for key in ('a','b'): self.store.record_intent(intent(key)).result(2)
        cursor=self.store.list_all(limit=1).result(2).next_cursor
        with self.assertRaises(ValueError): self.store.list_pending(cursor=cursor).result(2)
        cursor=self.store.list_for_parent(parent_command_id='parent',limit=1).result(2).next_cursor
        with self.assertRaises(ValueError):
            self.store.list_for_parent(parent_command_id='other',cursor=cursor).result(2)

    def test_cas_audit_idempotence_conflict_and_void_never_proves_stop(self):
        self.store.record_intent(intent()).result(2)
        args=dict(parent_command_id='parent',segment_id='s',goal_id=intent().goal_id,
                  verdict='checked',basis='no stop proof',operator='operator',source='manual',
                  expected_revision=0,at_monotonic_ns=1)
        review=self.store.record_review(**args).result(2)
        self.assertEqual(review, self.store.record_review(**args).result(2))
        with self.assertRaises(ValueError):
            self.store.record_review(**dict(args,basis='contradiction')).result(2)
        with self.assertRaises(ValueError):
            self.store.record_review(**dict(args,goal_id='f'*32,expected_revision=1)).result(2)
        saved=self.store.record_void(parent_command_id='parent',segment_id='s',reason='retired',
                                     expected_revision=1,at_monotonic_ns=2).result(2)
        self.assertTrue(saved.voided)
        self.assertEqual(saved.review_state,'pending')
        self.assertNotEqual(saved.recovery_disposition,'confirmed_stopped_without_result')

    def test_result_is_immutable_and_attempts_do_not_resolve(self):
        self.store.record_intent(intent()).result(2)
        saved=self.store.record_attempt(parent_command_id='parent',segment_id='s',kind='cancel',
                                        expected_revision=0,at_monotonic_ns=1).result(2)
        self.assertEqual((saved.attempt_seq,saved.review_state),(1,'pending'))
        args=dict(parent_command_id='parent',segment_id='s',outcome='succeeded',reason='result',
                  expected_revision=1,at_monotonic_ns=2)
        saved=self.store.record_outcome(**args).result(2)
        self.assertEqual(saved.review_state,'resolved')
        with self.assertRaises(ValueError):
            self.store.record_outcome(**dict(args,outcome='unknown',expected_revision=2)).result(2)
        self.assertTrue(self.store.health.blocked)
        self.assertEqual(self.read().outcome,'succeeded')
        self.assertEqual(self.read().last_review.verdict,'conflicting_outcome')
        self.assertIn('unknown',self.read().last_review.basis)

    def test_real_sql_write_fault_rolls_back_and_latches_health(self):
        self.store.record_intent(intent()).result(2)
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("CREATE TRIGGER fail_segment BEFORE INSERT ON segments BEGIN SELECT RAISE(ABORT,'injected disk failure'); END")
        with self.assertRaises(self.m.SegmentStoreFault):
            self.store.record_intent(intent('later')).result(2)
        self.assertTrue(self.store.health.faulted)
        with self.assertRaises(self.m.SegmentStoreFault):
            self.store.record_intent(intent('another')).result(2)
        with closing(sqlite3.connect(self.path)) as conn, conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM segments').fetchone()[0],1)

    def test_unsupported_or_corrupt_file_is_preserved(self):
        self.store.close()
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("UPDATE metadata SET version='b03.segment-intent.v1'")
        before=self.path.read_bytes()
        with self.assertRaises(self.m.SegmentStoreFault): self.m.SQLiteSegmentStore(self.path)
        self.assertEqual(self.path.read_bytes(),before)

    def test_close_rejects_new_work(self):
        self.store.close()
        with self.assertRaises(self.m.SegmentStoreFault): self.store.record_intent(intent()).result(2)

    def test_fault_rejects_already_queued_writes_too(self):
        with closing(sqlite3.connect(self.path)) as conn,conn:
            conn.execute("CREATE TRIGGER fail_one BEFORE INSERT ON segments WHEN NEW.segment_id='fault' BEGIN SELECT RAISE(ABORT,'writer fault'); END")
        entered=threading.Event(); release=threading.Event()
        def hold(conn):
            entered.set(); release.wait(2)
        held=self.store._submit(hold)
        self.assertTrue(entered.wait(1))
        first=self.store.record_intent(intent('fault'))
        second=self.store.record_intent(intent('after-fault'))
        release.set(); held.result(2)
        with self.assertRaises(self.m.SegmentStoreFault): first.result(2)
        with self.assertRaises(self.m.SegmentStoreFault): second.result(2)

    def test_queue_is_bounded_and_close_timeout_does_not_hang(self):
        self.store.close()
        self.store=self.m.SQLiteSegmentStore(self.path,queue_size=1)
        self.addCleanup(self.store.close)
        entered=threading.Event(); release=threading.Event()
        def hold(conn):
            entered.set(); release.wait(2)
        held=self.store._submit(hold)
        self.assertTrue(entered.wait(1))
        queued=self.store.record_intent(intent('queued'))
        try:
            with self.assertRaises(self.m.SegmentStoreFault): self.store.record_intent(intent('overflow')).result(1)
            self.assertTrue(self.store.health.blocked)
            with self.assertRaises(TimeoutError): self.store.close(timeout=.01)
        finally: release.set()
        held.result(2); queued.result(2)
        self.store.close()

    def test_corrupt_row_cannot_be_silently_recovered(self):
        self.store.record_intent(intent()).result(2)
        self.store.close()
        with closing(sqlite3.connect(self.path)) as conn,conn:
            conn.execute("UPDATE segments SET state=json_set(state,'$.record.task_id',null)")
        before=self.path.read_bytes()
        with self.assertRaises(self.m.SegmentStoreFault): self.m.SQLiteSegmentStore(self.path)
        self.assertEqual(self.path.read_bytes(),before)

    def test_historical_rows_require_recovery_before_new_intent(self):
        self.store.record_intent(intent()).result(2)
        self.store.close()
        self.store=self.m.SQLiteSegmentStore(self.path)
        self.addCleanup(self.store.close)
        self.assertTrue(self.store.health.blocked)
        self.assertIsNotNone(self.read())
        with self.assertRaises(self.m.SegmentStoreFault): self.store.record_intent(intent('new')).result(2)
        # Recovery bookkeeping remains possible while motion admission is closed.
        saved=self.store.record_attempt(parent_command_id='parent',segment_id='s',kind='cancel',
                                        expected_revision=0,at_monotonic_ns=1).result(2)
        self.assertEqual(saved.attempt_seq,1)


if __name__=='__main__': unittest.main()
