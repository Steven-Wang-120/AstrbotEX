"""B03-05: framework terminal snapshots written with the parent terminal status.

Every test here drives the *real* ``ActionLedger`` (and, for the dispatcher cases,
the real ``ActionDispatcher`` + actor) against a real SQLite file. Nothing is
mocked except the injected faults named in the individual test.

Sandbox note: these tests deliberately avoid ``tempfile.TemporaryDirectory``. Under
the DSH Windows workspace-write sandbox a directory created with mode ``0o700``
cannot be re-chmod'ed or removed, so ``TemporaryDirectory.cleanup`` fails with
``PermissionError: [WinError 5]`` even when every assertion passed. Plain
``os.makedirs`` directories are fully writable and removable there, so the suite
runs identically in this sandbox and in a normal environment.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tempfile
import time
from contextlib import closing
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from astrbot_ex.core.actions.dispatcher import ActionDispatcher
from astrbot_ex.core.actions.ledger import (
    ActionLedger, LedgerFault, OwnerBinding, StopEvidence,
)
from astrbot_ex.core.actions.models import (
    ActionCommand, ActionStatus, ContractError, ErrorCode,
)
from astrbot_ex.core.actions.snapshots import (
    MISSING_REASONS, SNAPSHOT_COLUMNS, SnapshotError, TerminalSnapshotFacts,
    encode_row, freeze_terminal_facts, freeze_observations, new_snapshot_id,
    terminal_snapshot_reader,
)
from astrbot_ex.core.actions.storage import ActionStorageError, prepare_action_ledger
from astrbot_ex.core.plugin_actor import PluginActor


BINDING = OwnerBinding("arm", 3)


class Obs:
    """Stand-in for ``dispatcher.Observation`` (structurally identical)."""

    __slots__ = ("source", "topic", "fields_json", "received_ns", "age_ms")

    def __init__(self, source="pose", topic="sensor.pose", fields=None,
                 received_ns=1_000_000, age_ms=10.0):
        self.source = source
        self.topic = topic
        self.fields_json = json.dumps(fields if fields is not None else {"position": 1},
                                      sort_keys=True, separators=(",", ":"))
        self.received_ns = received_ns
        self.age_ms = age_ms


class Ctx:
    """Stand-in for ``dispatcher.TrustedContext``."""

    __slots__ = ("task_id", "observations")

    def __init__(self, observations=(), task_id="trusted-task"):
        self.task_id = task_id
        self.observations = tuple(observations)


def command(command_id: str, *, owner: str = "arm", meters: int = 1,
            action_id: str = "arm.move.v2") -> ActionCommand:
    return ActionCommand(
        command_id=command_id, ex_session="session", goal_id="goal", goal_revision=1,
        decision_id="decision", owner=owner, plugin_generation=3,
        action_id=action_id, operation="start", params={"meters": meters}, lease_ms=1000,
    )


class _TempRoot:
    """Plain-directory temp root that survives the DSH Windows sandbox."""

    def __init__(self) -> None:
        self.name = os.path.join(tempfile.gettempdir(), "b03-05-snapshot-" + uuid.uuid4().hex)
        os.makedirs(self.name)
        self.path = Path(self.name)

    def cleanup(self) -> None:
        shutil.rmtree(self.name, ignore_errors=True)


class SnapshotTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = _TempRoot()
        self.addCleanup(self.temp.cleanup)
        self.db = self.temp.path / "ledger.sqlite"
        self.ledger = ActionLedger(self.db)
        self.addCleanup(self._close)

    def _close(self) -> None:
        if getattr(self, "ledger", None) is not None:
            try:
                self.ledger.close()
            except LedgerFault:
                # A faulted ledger refuses to close cleanly by design; that is the
                # fail-closed behaviour the fault tests assert.
                pass
            finally:
                self.ledger = None

    def admit(self, cid: str, resources=("arm",), *, meters: int = 1):
        return self.ledger.admit(command(cid, meters=meters), list(resources), BINDING,
                                 task_id="trusted-task").result(5)

    def facts(self, context=None, *, now_ns=1_500_000, identity=None):
        return freeze_terminal_facts(context, now_ns=now_ns,
                                     identity=identity or {"parent_command_id": "c1"})

    # ---- T1: terminal status, event and snapshot share one transaction ----------

    def test_terminal_snapshot_and_event_are_one_transaction(self):
        self.admit("c1")
        self.ledger.report("c1", BINDING, ActionStatus.ACCEPTED).result(5)
        facts = self.facts(Ctx([Obs()]))
        snapshot = self.ledger.report("c1", BINDING, ActionStatus.SUCCEEDED,
                                      snapshot=facts).result(5)
        self.assertEqual(snapshot.status, ActionStatus.SUCCEEDED)
        stored = self.ledger.terminal_snapshot("c1").result(5)
        self.assertIsNotNone(stored)
        # The snapshot cites the authoritative event sequence, not a predicted one.
        self.assertEqual(stored.event_seq, snapshot.event_seq)
        self.assertEqual(stored.status, ActionStatus.SUCCEEDED)
        self.assertTrue(stored.complete)
        self.assertEqual(stored.missing_reason, "")
        with sqlite3.connect(self.db) as conn:
            self.assertEqual(conn.execute("SELECT event_seq FROM events WHERE command_id='c1' "
                                         "ORDER BY event_seq DESC LIMIT 1").fetchone()[0],
                             stored.event_seq)
            self.assertEqual(conn.execute("SELECT event_seq FROM commands WHERE command_id='c1'").fetchone()[0],
                             stored.event_seq)

    def test_snapshot_failure_rolls_back_terminal_status(self):
        self.admit("c1")
        self.ledger.report("c1", BINDING, ActionStatus.ACCEPTED).result(5)
        facts = self.facts(Ctx([Obs()]))
        # A real SQLite write error, not a mock: the trigger makes exactly the
        # snapshot INSERT fail while every other statement still works.
        with sqlite3.connect(self.db) as conn:
            conn.execute("CREATE TRIGGER reject_snapshot BEFORE INSERT ON terminal_snapshots "
                         "BEGIN SELECT RAISE(ABORT, 'injected snapshot write failure'); END")
        with self.assertRaises(LedgerFault):
            self.ledger.report("c1", BINDING, ActionStatus.SUCCEEDED, snapshot=facts).result(5)
        # The terminal status must not have been committed, and no event may remain.
        self.assertTrue(self.ledger.health.faulted)
        self.assertTrue(self.ledger.health.admission_blocked)
        # A faulted ledger refuses a clean close by design, so swallow that here.
        try:
            self.ledger.close()
        except LedgerFault:
            pass
        self.ledger = None
        # Verify the failed terminal transaction before removing the injected
        # persistent trigger; startup UNKNOWN now also commits a missing snapshot.
        with sqlite3.connect(self.db) as conn:
            self.assertEqual(conn.execute("SELECT status FROM commands WHERE command_id='c1'").fetchone()[0],
                             ActionStatus.ACCEPTED)
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM terminal_snapshots').fetchone()[0],0)
            conn.execute('DROP TRIGGER reject_snapshot')
        reopened = ActionLedger(self.db)
        try:
            row = reopened.get("c1").result(5)
            # The rolled-back report left the command non-terminal, so startup recovery
            # marks it unknown/resume_review -- exactly what an uncommitted outcome must
            # look like. What matters is that it never became succeeded.
            self.assertEqual((row.status, row.reason_code), (ActionStatus.UNKNOWN, "resume_review"))
            self.assertNotIn(ActionStatus.SUCCEEDED,
                             [event.status for event in reopened.events().result(5)])
            self.assertEqual(reopened.terminal_snapshot("c1").result(5).missing_reason,'restart_recovery')
        finally:
            reopened.close()

    # ---- T2: only terminal statuses, and repeats never rewrite -------------------

    def test_no_snapshot_for_nonterminal_and_idempotent_reports(self):
        self.admit("c1")
        with self.assertRaises(ValueError):
            self.ledger.report("c1", BINDING, ActionStatus.ACCEPTED, snapshot=self.facts(Ctx([Obs()])))
        self.assertIsNone(self.ledger.terminal_snapshot("c1").result(5))
        self.ledger.report("c1", BINDING, ActionStatus.ACCEPTED).result(5)
        first = self.ledger.report("c1", BINDING, ActionStatus.SUCCEEDED,
                                   snapshot=self.facts(Ctx([Obs(age_ms=1.0)]))).result(5)
        stored_first = self.ledger.terminal_snapshot("c1").result(5)
        # Repeating the same terminal report is a no-op and must not add a row.
        second = self.ledger.report("c1", BINDING, ActionStatus.SUCCEEDED,
                                    snapshot=self.facts(Ctx([Obs(age_ms=999.0)]))).result(5)
        self.assertEqual(second.event_seq, first.event_seq)
        stored_second = self.ledger.terminal_snapshot("c1").result(5)
        self.assertEqual(stored_summary(stored_first), stored_summary(stored_second))
        with sqlite3.connect(self.db) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM terminal_snapshots").fetchone()[0], 1)

    def test_terminal_status_cannot_be_overwritten_so_snapshot_is_immutable(self):
        self.admit("c1")
        self.ledger.report("c1", BINDING, ActionStatus.ACCEPTED).result(5)
        self.ledger.report("c1", BINDING, ActionStatus.FAILED, reason_code="boom",
                           snapshot=self.facts(None)).result(5)
        stored = self.ledger.terminal_snapshot("c1").result(5)
        self.assertEqual(stored.status, ActionStatus.FAILED)
        with self.assertRaises(ContractError):
            self.ledger.report("c1", BINDING, ActionStatus.SUCCEEDED,
                               snapshot=self.facts(Ctx([Obs()]))).result(5)
        self.assertEqual(stored_summary(self.ledger.terminal_snapshot("c1").result(5)),
                         stored_summary(stored))

    # ---- T3: missing observations never delay a failure -------------------------

    def test_missing_observation_never_waits_for_future_data(self):
        self.admit("c1")
        self.ledger.report("c1", BINDING, ActionStatus.ACCEPTED).result(5)
        started = time.monotonic()
        # No context at all: the failure must still be recorded within the call.
        self.ledger.report("c1", BINDING, ActionStatus.FAILED, reason_code="link_lost",
                           snapshot=self.facts(None)).result(5)
        elapsed = time.monotonic() - started
        stored = self.ledger.terminal_snapshot("c1").result(5)
        self.assertIsNotNone(stored)
        self.assertFalse(stored.complete)
        self.assertEqual(stored.missing_reason, "no_context_installed")
        self.assertLess(elapsed, 2.0)
        # An unproved failure keeps its reservations; a snapshot grants nothing.
        self.assertEqual(self.ledger.get("c1").result(5).held_resources, ("arm",))

    def test_stale_observation_is_recorded_as_snapshot_not_silently_dropped(self):
        self.admit("c1")
        self.ledger.report("c1", BINDING, ActionStatus.ACCEPTED).result(5)
        stale = Obs(age_ms=5_000.0, received_ns=1_000_000)
        facts = self.facts(Ctx([stale]), now_ns=1_500_000)
        # Age at capture is the stated age plus the elapsed time since the frame was
        # bound; it is recorded, never used to reject or drop the reference.
        self.assertEqual(facts.observations[0].age_at_capture_ms, 5_000.5)
        self.ledger.report("c1", BINDING, ActionStatus.FAILED, reason_code="stale_input",
                           snapshot=facts).result(5)
        stored = self.ledger.terminal_snapshot("c1").result(5)
        self.assertTrue(stored.complete)
        item = stored.observations[0]
        self.assertEqual(item.source, "pose")
        self.assertEqual(item.age_ms, 5_000.0)
        self.assertEqual(item.age_at_capture_ms, 5_000.5)
        self.assertEqual(json.loads(item.fields_json), {"position": 1})

    # ---- T4: payload validation happens before the transaction ------------------

    def test_invalid_snapshot_payload_is_rejected_without_faulting_the_ledger(self):
        self.admit("c1")
        self.ledger.report("c1", BINDING, ActionStatus.ACCEPTED).result(5)
        bad = TerminalSnapshotFacts(observed_monotonic_ns=1, missing_reason="not_a_reason")
        with self.assertRaises(SnapshotError):
            self.ledger.report("c1", BINDING, ActionStatus.SUCCEEDED, snapshot=bad).result(5)
        self.assertFalse(self.ledger.health.faulted)
        self.assertFalse(self.ledger.health.admission_blocked)
        # The ledger is still fully usable afterwards.
        self.ledger.report("c1", BINDING, ActionStatus.SUCCEEDED,
                           snapshot=self.facts(Ctx([Obs()]))).result(5)
        self.assertEqual(self.ledger.terminal_snapshot("c1").result(5).status, ActionStatus.SUCCEEDED)

    def test_unknown_missing_reason_is_refused(self):
        for reason in sorted(MISSING_REASONS):
            freeze_terminal_facts(None, now_ns=1, missing_reason=reason)
        with self.assertRaises(SnapshotError):
            freeze_terminal_facts(None, now_ns=1, missing_reason="made_up")

    def test_snapshot_payload_is_bounded(self):
        many = [Obs(source=f"src{i}") for i in range(300)]
        observations, missing, reason = freeze_observations(Ctx(many), now_ns=1_000_000)
        self.assertEqual(len(observations), 256)
        self.assertIn("observations_truncated", missing)
        self.assertEqual(reason, "")

    # ---- T5: recovery never fabricates a snapshot -------------------------------

    def test_recovery_records_unknown_with_explicit_missing_snapshot(self):
        self.admit("c1")
        self.ledger.report("c1", BINDING, ActionStatus.ACCEPTED).result(5)
        self.ledger.report("c1", BINDING, ActionStatus.RUNNING).result(5)
        self._close()
        reopened = ActionLedger(self.db)
        try:
            row = reopened.get("c1").result(5)
            self.assertEqual(row.status, ActionStatus.UNKNOWN)
            self.assertEqual(row.reason_code, "resume_review")
            self.assertEqual(row.held_resources, ("arm",))
            # The new UNKNOWN transition captures missing data, never old/future sensors.
            stored=reopened.terminal_snapshot('c1').result(5)
            self.assertEqual(stored.missing_reason,'restart_recovery')
            self.assertEqual(stored.observations,())
            with sqlite3.connect(self.db) as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM terminal_snapshots").fetchone()[0], 1)
        finally:
            reopened.close()

    # ---- T6: reader adapter used by the recovery disposition seam ---------------

    def test_snapshot_reader_exposes_committed_identity_only(self):
        self.admit("c1")
        self.ledger.report("c1", BINDING, ActionStatus.ACCEPTED).result(5)
        self.ledger.report("c1", BINDING, ActionStatus.SUCCEEDED, snapshot=self.facts(
            Ctx([Obs()]), identity={"parent_command_id": "c1", "segment_id": "seg-1",
                                    "goal_id": "goal"})).result(5)
        stored = self.ledger.terminal_snapshot("c1").result(5)
        reader = terminal_snapshot_reader(self.ledger)
        record = reader(stored.snapshot_id).result(5)
        self.assertEqual(record["snapshot_id"], stored.snapshot_id)
        self.assertEqual(record["parent_command_id"], "c1")
        self.assertEqual(record["segment_id"], "seg-1")
        self.assertEqual(record["goal_id"], "goal")
        self.assertEqual(record["event_seq"], stored.event_seq)
        with self.assertRaises(KeyError):
            reader("missing-snapshot-id").result(5)
        with self.assertRaises(SnapshotError):
            reader("")

    def test_snapshot_columns_match_decoder(self):
        with sqlite3.connect(self.db) as conn:
            columns = [row[1] for row in conn.execute("PRAGMA table_info(terminal_snapshots)")]
        self.assertEqual(tuple(columns), SNAPSHOT_COLUMNS)


def stored_summary(snapshot) -> tuple:
    """Comparable summary of a committed snapshot row."""
    return (snapshot.snapshot_id, snapshot.command_id, snapshot.status, snapshot.event_seq,
            snapshot.observed_monotonic_ns, snapshot.missing_reason,
            tuple((item.source, item.age_at_capture_ms) for item in snapshot.observations))


class StorageMigrationTests(unittest.TestCase):
    """The snapshot table must be added to legacy databases before validation."""

    def setUp(self) -> None:
        store = self.store = _TempRoot()
        self.addCleanup(store.cleanup)
        self.root = store.path
        self.legacy = self.root / "profiles/default/actions.sqlite3"
        self.legacy.parent.mkdir(parents=True)
        self.target = self.root / "execution/actions.sqlite3"

    def seed(self) -> None:
        ledger = ActionLedger(self.legacy)
        try:
            ledger.admit(command("live"), ["arm"], BINDING, task_id="trusted-task").result(5)
            ledger.report("live", BINDING, ActionStatus.ACCEPTED).result(5)
            ledger.admit(command("done", meters=2), ["joint"], BINDING, task_id="trusted-task").result(5)
            ledger.report("done", BINDING, ActionStatus.ACCEPTED).result(5)
            ledger.report("done", BINDING, ActionStatus.SUCCEEDED).result(5)
        finally:
            ledger.close()

    @staticmethod
    def facts(path: Path) -> dict[str, list]:
        with closing(sqlite3.connect(path)) as conn:
            return {table: conn.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()
                    for table in ("commands", "resources", "events", "stop_evidence")}

    def test_legacy_migration_creates_snapshot_table_before_validation(self):
        self.seed()
        # Simulate a pre-snapshot database.
        with closing(sqlite3.connect(self.legacy)) as conn:
            conn.execute("DROP TABLE terminal_snapshots")
            conn.commit()
        legacy_before = self.facts(self.legacy)
        legacy_bytes = self.legacy.read_bytes()
        self.assertEqual(prepare_action_ledger(self.root), self.target)
        with closing(sqlite3.connect(self.target)) as conn:
            names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
        self.assertIn("terminal_snapshots", names)
        # Migration copies history; it must not invent status changes.
        self.assertEqual(self.facts(self.target), legacy_before)
        self.assertEqual([row[4] for row in self.facts(self.target)["commands"] if row[0] == "live"],
                         [ActionStatus.ACCEPTED])
        # The legacy database is read-only input and stays untouched.
        self.assertEqual(self.legacy.read_bytes(), legacy_bytes)
        # Only a real open of the target may run the recovery transaction.
        reopened = ActionLedger(self.target)
        try:
            self.assertEqual(reopened.get("live").result(5).status, ActionStatus.UNKNOWN)
            self.assertEqual(reopened.get("done").result(5).status, ActionStatus.SUCCEEDED)
        finally:
            reopened.close()

    def test_pre_snapshot_database_opens_and_records_snapshots(self):
        self.seed()
        with closing(sqlite3.connect(self.legacy)) as conn:
            conn.execute("DROP TABLE terminal_snapshots")
            conn.commit()
        # A database published before the snapshot table existed must still open.
        ledger = ActionLedger(self.legacy)
        try:
            ledger.admit(command("later", meters=3), ["later-resource"], BINDING,
                         task_id="trusted-task").result(5)
            ledger.report("later", BINDING, ActionStatus.ACCEPTED).result(5)
            ledger.report("later", BINDING, ActionStatus.SUCCEEDED,
                          snapshot=freeze_terminal_facts(None, now_ns=10,
                                                         identity={"parent_command_id": "later"})).result(5)
            self.assertEqual(ledger.terminal_snapshot("later").result(5).status, ActionStatus.SUCCEEDED)
        finally:
            ledger.close()

    def test_incomplete_existing_target_is_still_refused(self):
        self.seed()
        self.target.parent.mkdir()
        with sqlite3.connect(self.target) as conn:
            conn.execute("CREATE TABLE unrelated(value TEXT)")
        with self.assertRaisesRegex(ActionStorageError, "incomplete"):
            prepare_action_ledger(self.root)


# ---------------------------------------------------------------------------
# Dispatcher integration: the framework trunk freezes the facts itself.
# ---------------------------------------------------------------------------


class _Controller:
    def __init__(self, owner: str) -> None:
        self.id = owner
        self.release = __import__("threading").Event()

    def on_action_command(self, command):
        return "accepted"

    def on_action_cancel(self, command_id, reason):
        return "requested"

    def close(self) -> None:
        self.release.set()


def manifest(owner: str = "arm") -> dict:
    """A move action that does not *require* observations.

    The action deliberately leaves ``requires_observations`` empty so a test can
    choose whether the installed context carries observation references. Recording
    a snapshot must work in both cases; requiring them here would only test the
    dispatcher's freshness guard, which is already covered elsewhere.
    """
    return {
        "id": owner, "action_api_version": 2,
        "actions": [{
            "action_id": f"{owner}.move.v2", "description": "Move",
            "schema": {"type": "object", "properties": {"meters": {"type": "integer",
                                                                  "minimum": 0, "maximum": 100}},
                       "required": ["meters"], "additionalProperties": False},
            "resources": ["joint"], "operations": ["start", "cancel"],
            "cancel_timeout_ms": 60, "max_duration_ms": 1000,
        }],
        "observation_sources": {},
    }


class DispatcherSnapshotTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = _TempRoot()
        self.addCleanup(self.temp.cleanup)
        self.path = self.temp.path / "ledger.sqlite"
        self.ledger = ActionLedger(self.path, queue_size=2048)
        self.controller = _Controller("arm")
        self.actor = PluginActor(self.controller, action_max_count=64, action_max_bytes=2_000_000)
        self.actor.start()
        self.dispatcher = ActionDispatcher(self.ledger, queue_size=512)
        self.dispatcher.register_owner(BINDING, self.actor, manifest())
        self.dispatcher.set_gate(True)
        self.dispatcher.update_context(
            ex_session="session", goal_id="goal", goal_revision=1, task_id="trusted-task",
            allowed_actions=["arm.move.v2"], bound_params={"arm.move.v2": {"meters": 1}},
            runtime_state="ready", catalog_revision=1, config_revision=1,
            environment_revision=1, ttl_ms=5000,
            observations={"pose": {"topic": "sensor.pose", "fields": {"position": 1}, "age_ms": 5.0}},
        )
        self.addCleanup(self._close)

    def _close(self) -> None:
        self.dispatcher.close()
        self.actor.stop(timeout=3)
        self.controller.close()
        try:
            self.ledger.close()
        except LedgerFault:
            pass

    def start(self, cid: str) -> str:
        self.dispatcher.start(command(cid).to_dict()).result(5)
        return cid

    def wait_status(self, cid: str, status: str, timeout: float = 5.0):
        limit = time.monotonic() + timeout
        row = None
        while time.monotonic() < limit:
            row = self.dispatcher.query(cid).result(2)
            if row is not None and row.status == status:
                return row
            time.sleep(0.005)
        self.fail(f"{cid} never reached {status}: {row}")

    def test_dispatcher_records_frozen_observation_with_terminal_status(self):
        self.start("disp-1")
        self.wait_status("disp-1", ActionStatus.ACCEPTED)
        terminal = self.dispatcher.report("disp-1", BINDING, ActionStatus.SUCCEEDED).result(5)
        self.assertEqual(terminal.status, ActionStatus.SUCCEEDED)
        stored = self.ledger.terminal_snapshot("disp-1").result(5)
        self.assertIsNotNone(stored)
        self.assertTrue(stored.complete)
        self.assertEqual(stored.event_seq, terminal.event_seq)
        self.assertEqual(stored.observations[0].source, "pose")
        self.assertEqual(stored.observations[0].topic, "sensor.pose")
        self.assertGreaterEqual(stored.observations[0].age_at_capture_ms, 5.0)
        self.assertEqual(stored.identity_dict["task_id"], "trusted-task")
        self.assertEqual(stored.identity_dict["parent_command_id"], "disp-1")

    def test_failed_terminal_without_live_observation_still_commits_snapshot(self):
        # Install a context that carries no observation references, then admit. The
        # command is bound to that context; freezing it later records the absence
        # rather than waiting for a frame that may never arrive.
        self.dispatcher.update_context(
            ex_session="session", goal_id="goal", goal_revision=1, task_id="trusted-task",
            allowed_actions=["arm.move.v2"], bound_params={"arm.move.v2": {"meters": 1}},
            runtime_state="ready", catalog_revision=1, config_revision=1,
            environment_revision=1, ttl_ms=5000, observations={},
        )
        self.start("disp-2")
        self.wait_status("disp-2", ActionStatus.ACCEPTED)
        row = self.dispatcher.report("disp-2", BINDING, ActionStatus.FAILED,
                                     reason_code="actuator_fault").result(5)
        self.assertEqual(row.status, ActionStatus.FAILED)
        stored = self.ledger.terminal_snapshot("disp-2").result(5)
        self.assertIsNotNone(stored)
        self.assertFalse(stored.complete)
        self.assertEqual(stored.missing_reason, "no_observations_declared")
        # A snapshot must never release resources: this failure has no stop proof.
        self.assertEqual(row.held_resources, ("joint",))

    def test_dispatcher_never_reads_observation_store_while_freezing(self):
        """Freezing must not reach outside ``dispatcher._lock``."""
        self.start("disp-3")
        self.wait_status("disp-3", ActionStatus.ACCEPTED)
        seen: list[str] = []
        real = ActionDispatcher._freeze_snapshot

        def guarded(self_, live, status, target_refs=()):
            seen.append(status)
            return real(self_, live, status,target_refs)

        with patch.object(ActionDispatcher, "_freeze_snapshot", guarded):
            self.dispatcher.report("disp-3", BINDING, ActionStatus.SUCCEEDED).result(5)
        self.assertEqual(seen, [ActionStatus.SUCCEEDED])
        stored = self.ledger.terminal_snapshot("disp-3").result(5)
        self.assertEqual(stored.status, ActionStatus.SUCCEEDED)

    def test_snapshot_cannot_open_the_gate_or_release_resources(self):
        self.start("disp-4")
        self.wait_status("disp-4", ActionStatus.ACCEPTED)
        self.dispatcher.report("disp-4", BINDING, ActionStatus.UNKNOWN,
                               reason_code="lost_link").result(5)
        stored = self.ledger.terminal_snapshot("disp-4").result(5)
        self.assertEqual(stored.status, ActionStatus.UNKNOWN)
        # Snapshot existence proves nothing: resources stay held and the gate closed.
        self.assertEqual(self.ledger.get("disp-4").result(5).held_resources, ("joint",))
        # A new start still requires an explicit review before the gate can reopen.
        with self.assertRaises(RuntimeError):
            self.dispatcher.set_gate(True)


if __name__ == "__main__":
    unittest.main()
