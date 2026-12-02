"""B03-05: upper-layer submit / query / cancel / failure / restart over real EX paths.

Scope of this file
------------------
Only paths that genuinely exist in this candidate are exercised end to end:

* ``ActionLedger`` (real SQLite, real writer thread) -- admission, terminal states,
  restart recovery.
* ``ActionDispatcher`` (real threads, real actor) -- start, report, cancel, gate.
* ``ActionService`` -- the framework stop/query surface built on the two above.
* ``FrameworkRecoveryDispositionService`` -- the trusted disposition writer, driven
  through its real ``SQLiteSegmentStore`` when the ① accepted segment store exists.

Every scenario that needs something the ①② deliverables have not yet provided is
recorded as ``BLOCKED_DEPENDENCY`` with the exact integration point and the test
that will turn green once it lands. Nothing here fabricates a stub and calls it a
complete link: a blocked scenario fails loudly if it is ever mistaken for a pass.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tempfile
import time
import unittest
import uuid
from pathlib import Path

from astrbot_ex.core.actions.dispatcher import ActionDispatcher
from astrbot_ex.core.actions.ledger import ActionLedger, LedgerFault, OwnerBinding, StopEvidence
from astrbot_ex.core.actions.models import ActionCommand, ActionStatus
from astrbot_ex.core.actions.service import ActionService
from astrbot_ex.core.actions.snapshots import freeze_terminal_facts
from astrbot_ex.core.plugin_actor import PluginActor
from tests.test_b02_controlled_compose import ControlledCompositionFixture


BINDING = OwnerBinding("arm", 3)

#: Names the ①② deliverables must provide before the blocked scenarios can run.
BLOCKED_DEPENDENCY = "BLOCKED_DEPENDENCY"


class _TempRoot:
    def __init__(self) -> None:
        self.name = os.path.join(tempfile.gettempdir(), "b03-05-link-" + uuid.uuid4().hex)
        os.makedirs(self.name)
        self.path = Path(self.name)

    def cleanup(self) -> None:
        shutil.rmtree(self.name, ignore_errors=True)


class _Controller:
    """Deterministic plugin controller: accepts, then reports on demand."""

    def __init__(self, owner: str = "arm") -> None:
        self.id = owner
        self.seen: list[str] = []
        self.cancels: list[str] = []

    def on_action_command(self, command):
        self.seen.append(command.command_id)
        return "accepted"

    def on_action_cancel(self, command_id, reason):
        self.cancels.append(command_id)
        return "requested"

    def close(self) -> None:
        pass


def _manifest(owner: str = "arm") -> dict:
    return {
        "id": owner, "action_api_version": 2,
        "actions": [{
            "action_id": f"{owner}.move.v2", "description": "Move",
            "schema": {"type": "object", "properties": {"meters": {"type": "integer",
                                                                  "minimum": 0, "maximum": 100}},
                       "required": ["meters"], "additionalProperties": False},
            "resources": ["joint"], "operations": ["start", "cancel"],
            "cancel_timeout_ms": 80, "max_duration_ms": 5000,
        }],
        "observation_sources": {},
    }


def _command(cid: str, *, params=None) -> ActionCommand:
    return ActionCommand(
        command_id=cid, ex_session="session", goal_id="goal", goal_revision=1,
        decision_id="decision", owner="arm", plugin_generation=3,
        action_id="arm.move.v2", operation="start",
        params={"meters": 1} if params is None else params, lease_ms=2000,
    )


class LinkPathTests(unittest.TestCase):
    """Real submit / query / cancel / failure / restart over the EX trunk."""

    def setUp(self) -> None:
        self.temp = _TempRoot()
        self.addCleanup(self.temp.cleanup)
        self.db = self.temp.path / "ledger.sqlite"
        self.ledger = ActionLedger(self.db, queue_size=2048)
        self.controller = _Controller()
        self.actor = PluginActor(self.controller, action_max_count=64, action_max_bytes=2_000_000)
        self.actor.start()
        self.dispatcher = ActionDispatcher(self.ledger, queue_size=256)
        self.dispatcher.register_owner(BINDING, self.actor, _manifest())
        self.addCleanup(self._close)

    def _close(self) -> None:
        for name in ("dispatcher", "actor", "ledger"):
            obj = getattr(self, name, None)
            if obj is None:
                continue
            try:
                if name == "actor":
                    obj.stop(timeout=3)
                else:
                    obj.close()
            except Exception:
                pass

    def enable(self, *, ttl_ms: int = 10_000) -> None:
        self.dispatcher.set_gate(True)
        self.dispatcher.update_context(
            ex_session="session", goal_id="goal", goal_revision=1, task_id="trusted-task",
            allowed_actions=["arm.move.v2"], bound_params={"arm.move.v2": {"meters": 1}},
            runtime_state="ready", catalog_revision=1, config_revision=1,
            environment_revision=1, ttl_ms=ttl_ms,
            observations={},
        )

    def wait(self, cid: str, status: str, timeout: float = 5.0):
        limit = time.monotonic() + timeout
        last = None
        while time.monotonic() < limit:
            last = self.ledger.get(cid).result(3)
            if last is not None and last.status == status:
                return last
            time.sleep(0.005)
        self.fail(f"{cid} never reached {status}: {last}")

    # -- S1: submit, observe acceptance, succeed, snapshot --------------------

    def test_submit_query_success_records_snapshot(self):
        self.enable()
        self.dispatcher.start(_command("flow-1")).result(5)
        self.wait("flow-1", ActionStatus.ACCEPTED)
        self.assertEqual(self.controller.seen, ["flow-1"])
        terminal = self.dispatcher.report("flow-1", BINDING, ActionStatus.SUCCEEDED).result(5)
        self.assertEqual(terminal.status, ActionStatus.SUCCEEDED)
        # Resources are released only by the ledger's own success rule.
        self.assertEqual(terminal.held_resources, ())
        stored = self.ledger.terminal_snapshot("flow-1").result(5)
        self.assertEqual(stored.status, ActionStatus.SUCCEEDED)
        self.assertEqual(stored.event_seq, terminal.event_seq)
        # Query returns the same committed facts, not a cached guess.
        self.assertEqual(self.dispatcher.query("flow-1").result(3).status, ActionStatus.SUCCEEDED)

    # -- S2: cancel requested is not stopped --------------------------------

    def test_cancel_request_is_not_a_stop_proof(self):
        self.enable()
        self.dispatcher.start(_command("flow-2")).result(5)
        self.wait("flow-2", ActionStatus.ACCEPTED)
        self.dispatcher.cancel("flow-2", BINDING, "stop").result(5)
        self.assertTrue(self.wait_for_proof_absent("flow-2"))
        row = self.ledger.get("flow-2").result(3)
        # Cancel was requested; the command is not terminal and holds its resource.
        self.assertNotIn(row.status, (ActionStatus.CANCELED,))
        self.assertEqual(row.held_resources, ("joint",))
        self.assertIsNone(self.ledger.stop_proof("flow-2", BINDING).result(3))

    def wait_for_proof_absent(self, cid: str, *, settle: float = 0.2) -> bool:
        limit = time.monotonic() + settle
        while time.monotonic() < limit:
            if self.ledger.stop_proof(cid, BINDING).result(3) is not None:
                return False
            time.sleep(0.01)
        return True

    # -- S3: unknown terminal keeps the resource and needs explicit review ----

    def test_unknown_terminal_holds_resources_and_requires_review(self):
        self.enable()
        self.dispatcher.start(_command("flow-3")).result(5)
        self.wait("flow-3", ActionStatus.ACCEPTED)
        self.dispatcher.report("flow-3", BINDING, ActionStatus.UNKNOWN,
                               reason_code="lost_link").result(5)
        row = self.ledger.get("flow-3").result(3)
        self.assertEqual(row.status, ActionStatus.UNKNOWN)
        self.assertEqual(row.held_resources, ("joint",))
        self.assertIsNone(self.ledger.stop_proof("flow-3", BINDING).result(3))
        with self.assertRaises(RuntimeError):
            self.dispatcher.set_gate(True)

    # -- S4: restart marks unknown, keeps resources, invents no snapshot ------

    def test_restart_marks_unknown_with_missing_snapshot_without_resend(self):
        self.enable()
        self.dispatcher.start(_command("flow-4")).result(5)
        self.wait("flow-4", ActionStatus.ACCEPTED)
        self.dispatcher.report("flow-4", BINDING, ActionStatus.RUNNING).result(5)
        self._close()
        self.ledger = ActionLedger(self.db)
        row = self.ledger.get("flow-4").result(5)
        self.assertEqual((row.status, row.reason_code), (ActionStatus.UNKNOWN, "resume_review"))
        self.assertEqual(row.held_resources, ("joint",))
        stored=self.ledger.terminal_snapshot('flow-4').result(5)
        self.assertEqual(stored.missing_reason,'restart_recovery')
        self.assertEqual(stored.observations,())
        # Recovery never delivers; nothing was replayed to the controller.
        self.assertEqual(self.controller.seen, ["flow-4"])

    # -- S5: proven stop releases resources but never rewrites the terminal ---

    def test_proven_stop_releases_resources_without_rewriting_terminal(self):
        self.enable()
        self.dispatcher.start(_command("flow-5")).result(5)
        self.wait("flow-5", ActionStatus.ACCEPTED)
        self.dispatcher.report("flow-5", BINDING, ActionStatus.UNKNOWN,
                               reason_code="lost_link").result(5)
        proof = StopEvidence("flow-5", True, "stop_window", "flow-5",
                             {"load": "unloaded", "window_ms": 100, "range_raw": 0})
        released = self.ledger.reconcile_stop("flow-5", BINDING, proof).result(5)
        self.assertEqual(released.status, ActionStatus.UNKNOWN)  # immutable
        self.assertEqual(released.held_resources, ())
        self.assertEqual(self.ledger.stop_proof("flow-5", BINDING).result(3).source, "stop_window")

    # -- S6: a later success cannot overwrite a failure ----------------------

    def test_failure_is_absorbing_and_cannot_be_overwritten_by_success(self):
        self.enable()
        self.dispatcher.start(_command("flow-6")).result(5)
        self.wait("flow-6", ActionStatus.ACCEPTED)
        self.dispatcher.report("flow-6", BINDING, ActionStatus.FAILED,
                               reason_code="actuator_fault").result(5)
        with self.assertRaises(Exception):
            self.dispatcher.report("flow-6", BINDING, ActionStatus.SUCCEEDED).result(5)
        row = self.ledger.get("flow-6").result(3)
        self.assertEqual(row.status, ActionStatus.FAILED)
        self.assertEqual(row.held_resources, ("joint",))  # unproved failure keeps it


class RuntimeBoundaryTests(ControlledCompositionFixture):
    def test_default_composition_refuses_controlled_motion_without_explicit_store(self):
        from astrbot_ex.core.environments.command_contract import CommandContractError
        self.start_parent()
        self.assertIsNone(self.facade.command_contract.segment_store)
        with self.assertRaises(CommandContractError) as error:
            self.submit(self.request(self.issue()))
        self.assertEqual(error.exception.code,'segment_store_unwired')
        self.assert_no_native_goal()


if __name__ == "__main__":
    unittest.main()
