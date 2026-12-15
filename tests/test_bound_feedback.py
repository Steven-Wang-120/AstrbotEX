"""Bound actions can wait once for fresh, unpinned feedback before submission."""
from pathlib import Path
import time
import unittest
from unittest.mock import Mock, patch

from astrbot_ex.core.actions.ledger import OwnerBinding
from astrbot_ex.core.decision.action_prompts import ActionPrompts, ExpiredBindingFeedback
from astrbot_ex.core.decision.backends.openai_json import OpenAIJsonBackend
from astrbot_ex.core.step_input import parse_injection_batch
from tests import test_decision_service as fixtures
from tests.test_goal_manager import make_catalog
from tests.test_text_actions import move
from tests.test_upper_control_e2e import upper_batch


class BoundFeedbackTests(unittest.TestCase):
    setUp = fixtures.DecisionServiceTests.setUp
    tearDown = fixtures.DecisionServiceTests.tearDown
    create = fixtures.DecisionServiceTests.create

    def prepare(self, age_ms=90, *, provider_only=False):
        backend = OpenAIJsonBackend()
        backend.bind_actions = Mock(return_value=[move("demo", 3)])
        self.s = self.create(owners=("demo",), backend=backend, observe=not provider_only)
        self.owner = self.plugins["demo"]
        self.prompts = ActionPrompts(self.s.catalog, Path(self.tmp.name))
        self.s.configure_text_actions(self.prompts)
        self.store = self.s.observations
        if provider_only:
            self.store.configure(make_catalog(("demo",), observe=True).snapshot().entries)
        # The fixture declares an 80 ms TTL. Advance only the sensor clock.
        self.now = 1_000_000_000
        self.store._clock = lambda: self.now
        if age_ms is not None:
            self.publish(1)
            self.now += age_ms * 1_000_000

    def publish(self, seq, *, epoch="one", data=None):
        self.now += 1_000_000
        return self.store.ingest("demo_pose", {"position": seq} if data is None else data,
                                 source_epoch=epoch, seq=seq, source_timestamp=time.time())

    def submit(self):
        batch = upper_batch(["Perform the requested action once"])
        batch["ex_session"] = self.s.goals.ex_session
        result = self.s.submit_instruction(parse_injection_batch(batch))
        self.assertEqual(result["phase"], "injected", result)

    def waiting(self):
        self.submit()
        self.assertTrue(fixtures.wait_for(lambda: self.s._feedback_wait is not None), self.s.status())
        self.assertFalse(self.owner.commands)
        self.assertEqual(self.ledger.list_commands().result(1), ())

    def rejected(self, reason):
        self.assertTrue(fixtures.wait_for(lambda: self.s.primitives.phase == "rejected"), self.s.status())
        self.assertEqual(self.s.primitives.reason, reason)
        self.assertEqual(self.owner.commands, [])
        self.assertEqual(self.ledger.list_commands().result(1), ())

    def completes_once(self):
        self.assertTrue(self.owner.started.wait(1), self.s.status())
        cmd = self.owner.commands[0]
        self.assertEqual(cmd.params, {"meters": 3})
        self.assertTrue(fixtures.wait_for(lambda: self.ledger.get(cmd.command_id).result(1).status == "accepted"))
        self.dispatcher.report(cmd.command_id, OwnerBinding("demo", 1), "succeeded").result(1)
        self.assertTrue(fixtures.wait_for(lambda: self.s.primitives.phase == "completed"), self.s.status())
        self.assertEqual(len(self.owner.commands), 1)
        self.assertEqual(self.s.backend.bind_actions.call_count, 1)
        self.assertIsNone(self.s._feedback_wait)

    def test_recovers_once_without_replanning_or_duplicate_admission(self):
        self.prepare()
        self.waiting()
        self.assertFalse(self.publish(1))
        self.assertTrue(self.publish(2))
        self.completes_once()
        self.assertEqual(self.s._dispatch_snapshot.observations[0]["seq"], 2)

    def test_no_frame_is_not_a_transient_expiry(self):
        self.prepare(None)
        self.submit()
        self.rejected("bound_action_unavailable")
        self.assertFalse(any(d["outcome"] == "feedback_wait" for d in self.s.status()["decisions"]))

    def test_long_outage_is_not_deferred(self):
        self.prepare(500)
        self.submit()
        self.rejected("observation_expired")
        self.assertFalse(any(d["outcome"] == "feedback_wait" for d in self.s.status()["decisions"]))

    def test_timeout_is_terminal_and_late_frame_cannot_restart(self):
        self.prepare()
        self.waiting()
        self.rejected("observation_expired")
        self.publish(2)
        self.assertTrue(fixtures.wait_for(lambda: self.s.goals.phase == "idle"))
        rows = self.s.status()["decisions"]
        self.assertEqual(sum(d["outcome"] == "feedback_wait" for d in rows), 1)
        self.assertEqual(rows[-1]["failure_details"]["refresh_result"], "deadline")
        self.assertEqual(self.ledger.list_commands().result(1), ())

    def test_restarted_source_cannot_satisfy_wait(self):
        self.prepare()
        self.waiting()
        self.publish(2, epoch="two")
        self.rejected("observation_source_epoch_changed")

    def test_invalid_replacement_fails_immediately(self):
        self.prepare()
        self.waiting()
        self.publish(2, data={})
        self.rejected("missing_required_fields")

    def test_cancel_during_wait_revokes_submission(self):
        self.prepare()
        self.waiting()
        self.s.request_stop("operator")
        self.publish(2)
        self.assertTrue(fixtures.wait_for(lambda: self.s.goals.phase == "idle"))
        self.assertEqual(self.s.primitives.phase, "canceled")
        self.assertEqual(self.ledger.list_commands().result(1), ())

    def test_authority_change_during_wait_is_rechecked(self):
        self.prepare()
        self.waiting()
        with self.s._condition:
            self.s.config_revision += 1
            self.publish(2)
        self.rejected("config_revision_changed")

    def test_provider_can_defer_and_reject_changed_parameters(self):
        self.prepare(provider_only=True)
        original = self.prompts.execution_params
        calls = []

        def check(binding):
            params = original(binding)
            calls.append(params)
            if len(calls) == 1:
                return params
            row, = self.store.snapshot(["demo_pose"])
            if row["health"]["status"] == "stale":
                raise ExpiredBindingFeedback("feedback_unavailable", row)
            return {"meters": 4}

        with patch.object(self.prompts, "execution_params", side_effect=check):
            self.waiting()
            self.publish(2)
            self.rejected("task_binding_changed")
        self.assertEqual(len(calls), 3)

    def test_fresh_frame_needs_no_wait(self):
        self.prepare(0)
        self.submit()
        self.completes_once()
        self.assertFalse(any(d["outcome"] == "feedback_wait" for d in self.s.status()["decisions"]))

    def test_second_expiry_cannot_renew_the_wait(self):
        self.prepare()
        self.waiting()
        with self.s._condition:
            self.publish(2)
            self.now += 90_000_000
        self.rejected("observation_expired")
        self.assertEqual(sum(d["outcome"] == "feedback_wait" for d in self.s.status()["decisions"]), 1)

    def test_target_bound_to_original_frame_is_never_refreshed(self):
        backend = OpenAIJsonBackend()
        self.s, _, params = fixtures.DecisionServiceTests._canonical_target_service(self, backend)
        entry, = self.s.catalog.snapshot().entries
        action, = entry["manifest"]["actions"]
        self.owner = self.plugins[entry["owner"]]
        backend.bind_actions = Mock(return_value=[{"action_id": action["action_id"], "params": params}])
        self.s.configure_text_actions(ActionPrompts(self.s.catalog, Path(self.tmp.name)))
        store = self.s.observations
        received = store.snapshot(action["requires_observations"])[0]["received_monotonic_ns"]
        store._clock = lambda: received + 2_100_000_000
        self.submit()
        self.rejected("observation_expired")
        self.assertFalse(any(d["outcome"] == "feedback_wait" for d in self.s.status()["decisions"]))

    def test_expiry_during_the_ordered_read_can_recover(self):
        self.prepare(0)
        original = self.s._apply

        def expire_before_admission(snapshot, decision):
            self.now += 90_000_000
            return original(snapshot, decision)

        with patch.object(self.s, "_apply", side_effect=expire_before_admission):
            self.waiting()
        self.publish(2)
        self.completes_once()

    def test_deadline_is_checked_again_after_ordered_io(self):
        self.prepare()
        self.waiting()
        deadline = self.s._feedback_wait.deadline_ns
        original = self.s._apply

        def late(snapshot, decision):
            with patch.object(self.s, "_clock", return_value=deadline):
                return original(snapshot, decision)

        with patch.object(self.s, "_apply", side_effect=late):
            self.publish(2)
            self.rejected("observation_expired")
        self.assertEqual(self.s.status()["decisions"][-1]["failure_details"]["refresh_result"], "deadline")
