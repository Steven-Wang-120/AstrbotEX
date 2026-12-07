from types import SimpleNamespace
import threading
import unittest
from unittest.mock import Mock, patch

from astrbot_ex.core.actions.ledger import OwnerBinding
from astrbot_ex.core.decision.backends.structured import StructuredBackend
from astrbot_ex.core.step_input import StepInputError, parse_injection_batch
from tests import test_decision_service as fixtures
from tests.test_upper_control_e2e import upper_batch


class PrimitiveDispatchTests(unittest.TestCase):
    def setUp(self):
        fixtures.DecisionServiceTests.setUp(self, publish_progress=True)

    tearDown = fixtures.DecisionServiceTests.tearDown
    create = fixtures.DecisionServiceTests.create

    def make(self, backend=None, *, owner_id="arm"):
        service = self.create(backend=backend or StructuredBackend())
        self.provider = Mock(catalog={"actions": ["arm.move.v1"]}, result_scope="joint_control",
                             failure_prefix="command_", status_fields={})
        self.provider.execution_params.side_effect = lambda b: b["params"]
        def bind(action):
            if set(action) != {"joint", "action_id", "params"} or action["action_id"] != "arm.move.v1":
                raise ValueError("invalid_action")
            return {"state": "ready", **action}
        self.provider.bind_structured.side_effect = bind
        service.set_primitive_owner(SimpleNamespace(create_primitive_provider=lambda *_: self.provider), None, owner_id=owner_id)
        self.batch = upper_batch(["Move arm"])
        self.batch["ex_session"] = service.goals.ex_session
        self.action = {"joint": "arm", "action_id": "arm.move.v1", "params": {"meters": 3}}
        return service

    def deliver(self, structured):
        if structured:
            self.batch["segments"][0]["structured_action"] = self.action
        return self.service.submit_instruction(parse_injection_batch(self.batch))

    def assert_completed(self):
        self.assertTrue(fixtures.wait_for(lambda: len(self.plugins["arm"].commands) == 1), self.service.status())
        cmd = self.plugins["arm"].commands[0].to_dict()
        self.assertEqual(cmd["params"], self.action["params"])
        cid = cmd["command_id"]
        self.assertTrue(fixtures.wait_for(lambda: self.ledger.get(cid).result(1).status == "accepted"))
        self.dispatcher.report(cid, OwnerBinding("arm", 1), "succeeded").result(1)
        self.assertTrue(fixtures.wait_for(lambda: self.service.primitives.phase == "completed"), self.service.status())
        step = self.service.primitives.status()["steps"][0]
        self.assertEqual(step["commands"][0]["status"], "succeeded")
        self.assertLessEqual(step["binding_completed_ns"], step["action_submit_ns"])
        self.assertLessEqual(step["action_submit_ns"], step["completed_ns"])
        self.assertEqual(len(self.plugins["arm"].commands), 1)

    def test_active_primitive_keeps_polling_while_ledger_writer_is_busy(self):
        service = self.make()
        self.deliver(True)
        self.assertTrue(fixtures.wait_for(lambda: self.plugins["arm"].commands))
        cid = self.plugins["arm"].commands[0].command_id
        self.assertTrue(fixtures.wait_for(lambda: self.ledger.get(cid).result(1).status == "accepted"))
        entered, release = threading.Event(), threading.Event()

        def hold_writer(conn):
            entered.set()
            if not release.wait(5):
                raise RuntimeError("test did not release writer")

        busy = self.ledger._submit(hold_writer)
        try:
            self.assertTrue(entered.wait(2))
            # Two successive periodic observations rule out an already-running tick.
            for _ in range(2):
                previous = service._last_poll_ns
                self.assertTrue(fixtures.wait_for(lambda: service._last_poll_ns > previous))
            self.assertEqual(service.primitives.phase, "running")
        finally:
            release.set()
        busy.result(2)
        self.assert_completed()

    def test_structured_input_executed_once_without_model_or_camera(self):
        backend = StructuredBackend()
        backend.decide = Mock(side_effect=AssertionError("unexpected model poll"))
        self.make(backend)
        self.assertEqual(self.deliver(True)["phase"], "injected")
        self.assert_completed()
        self.provider.context.assert_not_called()
        self.provider.structured_context.assert_not_called()
        backend.decide.assert_not_called()

    def test_bound_action_refreshes_after_slow_authority_read_and_sends_once(self):
        service = self.make()
        original_apply, original_poll, original_clock = service._apply, service._poll_rows, service._clock
        elapsed = [0]
        old = []
        def slow_poll():
            original_poll()
            elapsed[0] += 2_100_000_000
        def apply(snapshot, decision):
            old.append(snapshot)
            with patch.object(service, '_poll_rows', side_effect=slow_poll):
                return original_apply(snapshot, decision)
        with patch.object(service, '_clock', side_effect=lambda: original_clock()+elapsed[0]), \
                patch.object(service, '_apply', side_effect=apply):
            self.deliver(True)
            self.assert_completed()
        self.assertEqual(len(old), 1)
        self.assertNotEqual(service._dispatch_snapshot.snapshot_id, old[0].snapshot_id)

    def test_bound_refresh_rejects_authority_change_during_read(self):
        service = self.make()
        original_apply, original_poll = service._apply, service._poll_rows
        def changed_poll():
            original_poll()
            service.config_revision += 1
        def apply(snapshot, decision):
            with patch.object(service, '_poll_rows', side_effect=changed_poll):
                return original_apply(snapshot, decision)
        with patch.object(service, '_apply', side_effect=apply):
            self.deliver(True)
            self.assertTrue(fixtures.wait_for(lambda: service.primitives.phase == 'rejected'))
        self.assertEqual(service.primitives.reason, 'config_revision_changed')
        self.assertEqual(self.plugins['arm'].commands, [])

    def test_bound_refresh_rejects_goal_stop_during_read(self):
        service = self.make()
        original_apply, original_poll = service._apply, service._poll_rows
        def stopped_poll():
            original_poll()
            service.request_stop('operator_during_authority_read')
        def apply(snapshot, decision):
            with patch.object(service, '_poll_rows', side_effect=stopped_poll):
                return original_apply(snapshot, decision)
        with patch.object(service, '_apply', side_effect=apply):
            self.deliver(True)
            self.assertTrue(fixtures.wait_for(lambda: service.primitives.phase == 'canceled'))
        self.assertEqual(self.plugins['arm'].commands, [])

    def test_model_response_is_not_refreshed_after_slow_authority_read(self):
        from astrbot_ex.core.decision.backends import MockBackend
        from tests.test_goal_manager import goal_payload
        service = self.create(backend=MockBackend(kind='start'))
        original_apply, original_poll, original_clock = service._apply, service._poll_rows, service._clock
        elapsed = [0]
        def slow_poll():
            original_poll()
            elapsed[0] += 2_100_000_000
        def apply(snapshot, decision):
            with patch.object(service, '_poll_rows', side_effect=slow_poll):
                return original_apply(snapshot, decision)
        with patch.object(service, '_clock', side_effect=lambda: original_clock()+elapsed[0]), \
                patch.object(service, '_apply', side_effect=apply):
            service.submit_goal(goal_payload(service.goals, 1, ('arm',)))
            self.assertTrue(fixtures.wait_for(lambda: any(
                d['reason_code'] == 'snapshot_age_expired' for d in service._decisions)))
            self.assertEqual(self.plugins['arm'].commands, [])

    def test_stop_can_cancel_while_provider_resolves_a_fresh_target(self):
        self.make()
        entered, resume = threading.Event(), threading.Event()
        def execution(binding):
            entered.set()
            if not resume.wait(3):
                raise TimeoutError("test stop blocked by provider lock")
            return binding["params"]
        self.provider.execution_params.side_effect = execution
        self.deliver(True)
        self.assertTrue(entered.wait(2))
        self.service.request_stop("operator")
        resume.set()
        self.assertTrue(fixtures.wait_for(lambda: self.service.primitives.phase == "canceled"))
        self.assertEqual(self.plugins["arm"].commands, [])

    def test_invalid_structured_action_does_not_reach_owner(self):
        self.make()
        self.action["unexpected"] = 42
        self.assertEqual(self.deliver(True)["phase"], "rejected")
        self.assertEqual(self.service.primitives.status()["phase"], "rejected")
        self.assertEqual(self.plugins["arm"].commands, [])

    def test_provider_cannot_start_another_owners_action(self):
        self.make(owner_id="other")
        self.assertEqual(self.deliver(True)["phase"], "injected")
        self.assertTrue(fixtures.wait_for(lambda: self.service.primitives.phase == "rejected"),
                        self.service.status())
        self.assertEqual(self.service.primitives.reason, "bound_action_unavailable")
        self.assertEqual(self.plugins["arm"].commands, [])

    def test_structured_action_participates_in_receipt_digest_and_is_frozen(self):
        raw = upper_batch(["Move arm"])
        plain = parse_injection_batch(raw)
        raw["segments"][0]["structured_action"] = {"joint": "arm", "action_id": "arm.move.v1", "params": {"meters": 3}}
        with_action = parse_injection_batch(raw)
        original_hash = with_action.payload_hash
        raw["segments"][0]["structured_action"]["params"]["meters"] = 9
        self.assertEqual(with_action.payload_hash, original_hash)
        self.assertNotEqual(plain.payload_hash, original_hash)
        self.assertNotEqual(parse_injection_batch(raw).payload_hash, original_hash)
        raw["segments"][0]["structured_action"] = None
        with self.assertRaises(StepInputError):
            parse_injection_batch(raw)
