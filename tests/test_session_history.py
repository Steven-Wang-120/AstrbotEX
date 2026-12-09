"""Exercise the real writer, restart migration and review gate without any hardware."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from astrbot_ex.core.actions.dispatcher import ActionDispatcher
from astrbot_ex.core.actions.history import segment_journal_path
from astrbot_ex.core.actions.ledger import ActionLedger, OwnerBinding, StopEvidence
from astrbot_ex.core.actions.models import ActionCommand
from astrbot_ex.core.actions.segments import SQLiteSegmentStore
from astrbot_ex.core.actions.service import ActionService
from astrbot_ex.core.decision.catalog import CapabilityCatalog
from astrbot_ex.core.event_bus import EventBus


class SessionHistoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.owner = OwnerBinding("arm", 1)
        self.open()

    def open(self):
        path = segment_journal_path(self.root)
        self.store = SQLiteSegmentStore(path)
        self.addCleanup(self.store.close)
        self.ledger = ActionLedger(path.with_name("actions.sqlite3"), start_session=True, segment_path=path,
                                   publish_progress=True)
        self.addCleanup(self.ledger.close)

    def restart(self):
        self.ledger.close()
        self.store.close()
        self.open()

    def admit(self, cid, resources=()):
        command = ActionCommand(command_id=cid, ex_session="test", goal_id="goal", goal_revision=1,
                                decision_id="dec", owner="arm", plugin_generation=1, action_id="arm.move.v1",
                                operation="start", params={}, lease_ms=1000)
        return self.ledger.admit(command, resources, self.owner, task_id="task").result(3)

    def complete(self, cid):
        self.assertTrue(self.admit(cid).admitted_new)
        self.ledger.report(cid, self.owner, "accepted").result(3)
        return self.ledger.report(cid, self.owner, "succeeded").result(3)

    def test_ten_results_no_tombstone_and_active_survives_pressure_and_restart(self):
        self.admit("current", ("joint",))
        for i in range(14):
            self.complete(f"done-{i:02}")
        rows = self.ledger.list_commands().result(3)
        self.assertEqual({r.command_id for r in rows}, {"current", *(f"done-{i:02}" for i in range(4,14))})
        self.assertEqual(len(self.ledger.events().result(3)), 10)
        self.assertEqual(len(self.ledger.step_facts("task","goal").result(3)), 11)
        self.assertFalse(self.admit("done-13").admitted_new)
        self.complete("done-00")
        self.restart()
        remaining = self.ledger.list_commands().result(3)
        self.assertEqual([(r.command_id,r.status,r.held_resources) for r in remaining],
                         [("current","unknown",("joint",))])
        self.assertEqual(self.ledger.events().result(3), ())
        dispatcher = ActionDispatcher(self.ledger)
        try:
            self.assertTrue(dispatcher.blocked)
            with self.assertRaises(RuntimeError):
                dispatcher.review_stops().result(3)
        finally:
            dispatcher.close()

    def test_settled_uncertainty_never_consults_historical_proof(self):
        self.admit("failed", ("joint",))
        self.ledger.report("failed", self.owner, "unknown").result(3)
        self.ledger.reconcile_stop("failed", self.owner, StopEvidence("failed",True,"owner","stopped")).result(3)
        dispatcher = ActionDispatcher(self.ledger)
        try:
            svc = ActionService(self.ledger,dispatcher,CapabilityCatalog())
            with patch.object(self.ledger, "stop_proof", side_effect=AssertionError("read historical proof")):
                self.assertFalse(dispatcher.blocked)
                self.assertEqual(dispatcher.recover().result(3), ())
                self.assertTrue(svc.await_stop_proof())
                self.assertEqual(dispatcher.review_stops().result(3), ())
        finally:
            dispatcher.close()
        self.restart()
        self.assertIsNone(self.ledger.get("failed").result(3))

    def test_log_bound_and_new_session(self):
        bus = EventBus(1000)
        for i in range(17):
            bus.emit("fault", str(i))
        self.assertEqual([e.message for e in bus.recent(999)], list(map(str,range(7,17))))
        self.assertEqual(EventBus().recent(), [])


    def test_target_ring_preserves_an_active_parent_and_pending_callback(self):
        from types import SimpleNamespace as NS
        from astrbot_ex.core.environments.target_registry import TargetRegistry
        registry = TargetRegistry(None)
        operation = NS(_port=NS(native=object()))
        for i in range(17):
            rec = NS(parent_command_id=f"p{i:02}",segment_id="s",goal_id=f"g{i}",owner_id="arm",
                     owner_generation=1,task_id="t")
            key,_ = registry.register(rec, operation, ("axis",), None, "test")
            with registry._lock:
                target = registry._entries[key]
                target.committed_outcome = "succeeded"
                if i == 1:
                    target.pending_writes = 1
            if i:
                registry.parent_settled(rec.parent_command_id)
        self.assertEqual({t.parent_command_id for t in registry.snapshots()},
                         {"p00","p01",*(f"p{i:02}" for i in range(7,17))})
        with registry._lock:
            registry._entries[("p01","s","g1")].pending_writes = 0
            registry._publish_barriers_locked()
        self.assertNotIn("p01", {t.parent_command_id for t in registry.snapshots()})
        registry.close()

    def test_forgotten_parent_does_not_replay_its_only_child(self):
        from tests.test_segment_store import intent
        child = intent(parent="reused")
        self.admit("reused")
        self.store.record_intent(child).result(2)
        self.store.record_outcome(parent_command_id="reused", segment_id="s", outcome="succeeded",
                                  reason="done", expected_revision=0, at_monotonic_ns=1).result(2)
        self.ledger.report("reused", self.owner, "accepted").result(2)
        self.ledger.report("reused", self.owner, "succeeded").result(2)
        for i in range(10):
            self.complete(f"other-{i}")
        self.assertIsNone(self.ledger.get("reused").result(2))
        self.assertEqual(self.store.list_all().result(2).items, ())
        self.assertTrue(self.admit("reused").admitted_new)
        self.assertNotEqual(self.store.record_intent(child).result(2).outcome, "existing")

    def test_current_parent_keeps_child_identity_beyond_ten_others(self):
        from tests.test_segment_store import intent
        keep = intent(parent="current")
        self.admit("current", ("axis",))
        self.store.record_intent(keep).result(2)
        self.store.record_outcome(parent_command_id="current", segment_id="s", outcome="succeeded",
                                  reason="done", expected_revision=0, at_monotonic_ns=1).result(2)
        for i in range(12):
            parent=f"history-{i}"
            rec=intent(parent=parent)
            self.admit(parent)
            self.store.record_intent(rec).result(2)
            self.store.record_outcome(parent_command_id=parent,segment_id="s",outcome="succeeded",
                                      reason="done",expected_revision=0,at_monotonic_ns=1).result(2)
            self.ledger.report(parent,self.owner,"accepted").result(2)
            self.ledger.report(parent,self.owner,"succeeded").result(2)
        self.assertEqual(len(self.store.list_all().result(2).items),11)
        self.assertEqual(self.store.record_intent(keep).result(2).outcome, "existing")
        self.restart()
        self.assertEqual(len(self.store.list_all().result(2).items),1)
        self.assertEqual(self.ledger.get("current").result(2).status, "unknown")
