"""Execution authority reads must fence commits and retain stop/resource facts."""
import tempfile
import threading
import unittest
from pathlib import Path

from astrbot_ex.core.actions.dispatcher import ActionDispatcher
from astrbot_ex.core.actions.ledger import ActionLedger, OwnerBinding, StopEvidence
from astrbot_ex.core.actions.models import ActionCommand


class ExecutionSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ledger = ActionLedger(Path(self.tmp.name)/'actions.sqlite', publish_progress=True)
        self.binding = OwnerBinding('arm', 1)

    def tearDown(self):
        self.ledger.close()
        self.tmp.cleanup()

    def admit(self, cid, resources=()):
        command = ActionCommand(command_id=cid, ex_session='session', goal_id='goal',
            goal_revision=1, decision_id='decision', owner='arm', plugin_generation=1,
            action_id='arm.move.v1', operation='start', params={}, lease_ms=1000)
        self.ledger.admit(command, resources, self.binding, task_id='task').result(2)
        self.ledger.report(cid, self.binding, 'unknown').result(2)

    def test_ordered_read_waits_for_commit_and_returns_matching_reservations_and_proof(self):
        self.admit('a', ('axis',))
        entered, release = threading.Event(), threading.Event()
        def pause():
            entered.set()
            if not release.wait(5):
                raise RuntimeError('writer was not released')
            return 0
        def install(conn):
            conn.create_function('pause_release', 0, pause)
            conn.execute('CREATE TEMP TRIGGER pause_release AFTER DELETE ON resources '
                         'BEGIN SELECT pause_release(); END')
        self.ledger._submit(install).result(2)
        pending = self.ledger.reconcile_stop('a', self.binding, StopEvidence('a', True, 'fixture', 'stop'))
        try:
            self.assertTrue(entered.wait(2))
            ordered = self.ledger.execution_snapshot()
            self.assertFalse(ordered.done())
            rows, proven = self.ledger.committed_progress()
            self.assertEqual((rows[0].held_resources, proven), (('axis',), frozenset()))
        finally:
            release.set()
        pending.result(2)
        rows, proven = ordered.result(2)
        self.assertEqual((rows[0].status, rows[0].held_resources, proven),
                         ('unknown', (), frozenset({'a'})))

    def test_unproven_and_held_uncertainty_are_never_hidden(self):
        for cid, resources in [('unproven', ()), ('held', ('axis',)), ('stopped', ())]:
            self.admit(cid, resources)
        self.ledger.reconcile_stop('stopped', self.binding,
                                  StopEvidence('stopped', True, 'fixture', 'stop')).result(2)
        rows, proven = self.ledger.execution_snapshot().result(2)
        self.assertEqual(len(rows), 3)
        self.assertEqual(proven, frozenset({'stopped'}))
        self.assertEqual(next(r for r in rows if r.command_id == 'held').held_resources, ('axis',))

    def test_invalid_stored_proof_fails_closed(self):
        self.admit('a')
        self.ledger._publish_progress = False
        self.ledger._submit(lambda conn: conn.execute(
            "INSERT INTO stop_evidence(command_id,source,reference,scope_json) VALUES ('a','','ref',NULL)"
        )).result(2)
        with self.assertRaises(Exception):
            self.ledger.execution_snapshot().result(2)

    def test_review_waits_for_stop_commit_and_leaves_send_gate_closed(self):
        self.admit('review', ('axis',))
        dispatcher=ActionDispatcher(self.ledger)
        entered, release=threading.Event(),threading.Event()
        def pause(conn):
            entered.set()
            if not release.wait(5):raise RuntimeError('writer not released')
        self.ledger._submit(pause)
        self.assertTrue(entered.wait(2))
        pending=self.ledger.reconcile_stop('review',self.binding,StopEvidence('review',True,'fixture','idle'))
        try:
            reviewed=dispatcher.review_stops()
            self.assertFalse(reviewed.done())
            self.assertEqual(self.ledger.committed_progress()[1],frozenset())
            release.set()
            pending.result(2)
            rows=reviewed.result(2)
            self.assertEqual((rows[0].status,rows[0].held_resources),('unknown',()))
            self.assertFalse(dispatcher.blocked)
            self.assertFalse(dispatcher._gate)
        finally:
            release.set();dispatcher.close()

    def test_review_does_not_clear_missing_proof_or_held_resource(self):
        self.admit('unproven')
        self.admit('held',('axis',))
        dispatcher=ActionDispatcher(self.ledger)
        try:
            dispatcher.recover().result(2)
            with self.assertRaisesRegex(RuntimeError,'committed stop proof'):
                dispatcher.review_stops().result(2)
            self.assertTrue(dispatcher.blocked)
            self.ledger.reconcile_stop('unproven',self.binding,StopEvidence('unproven',True,'fixture','idle')).result(2)
            with self.assertRaisesRegex(RuntimeError,'committed stop proof'):
                dispatcher.review_stops().result(2)
            self.assertTrue(dispatcher.blocked)
            self.assertEqual(self.ledger.get('held').result(2).held_resources,('axis',))
            self.assertFalse(dispatcher._gate)
        finally:dispatcher.close()

    def test_review_refuses_a_live_action(self):
        command=ActionCommand(command_id='live',ex_session='session',goal_id='goal',goal_revision=1,
            decision_id='decision',owner='arm',plugin_generation=1,action_id='arm.move.v1',
            operation='start',params={},lease_ms=1000)
        self.ledger.admit(command,(),self.binding,task_id='task').result(2)
        dispatcher=ActionDispatcher(self.ledger)
        try:
            with self.assertRaisesRegex(RuntimeError,'live action remains'):
                dispatcher.review_stops().result(2)
            self.assertFalse(dispatcher._gate)
        finally:dispatcher.close()
