"""Local-only recovery scenarios with real dispatcher, journal and fake owners."""
from unittest.mock import patch

from astrbot_ex.core.actions.ledger import OwnerBinding, StopEvidence
from tests.test_decision_service import wait_for
from tests.wiring_fixture import WiringFixture


class AutomaticRecoveryTests(WiringFixture):
    def test_observation_time_is_per_failure_and_independent_of_device(self):
        from types import SimpleNamespace
        from astrbot_ex.core.decision.action_recovery import _observation_deadline

        def failure(elapsed):
            return SimpleNamespace(details={"stop_window": {"elapsed_ms": elapsed}}), {}

        with patch("astrbot_ex.core.decision.action_recovery.time.monotonic", return_value=10):
            self.assertEqual(_observation_deadline([failure(3000)]), 10)
            self.assertEqual(_observation_deadline([failure(3000), failure(750)]), 12.25)
            for invalid in (True, -1, None, float("nan"), "3000"):
                self.assertEqual(_observation_deadline([failure(invalid)]), 13)

    def test_context_keeps_optional_telemetry_local(self):
        from types import SimpleNamespace
        self.execute()
        manifest = {"actions": [{"requires_observations": ["scene"]}],
                    "observation_sources": {"scene": {}, "private_sensor": {}}}
        entry = {"manifest": manifest, "owner": "device", "generation": 1, "guide": {}, "available": True}
        with patch.object(self.s.catalog, "snapshot", return_value=SimpleNamespace(entries=[entry], revision=1)), \
                patch.object(self.s.observations, "snapshot", return_value=[]) as read:
            self.c.context()
            read.assert_called_once_with({"scene"})

    def start_goal(self, *, proof=True, owners=("arm",)):
        self.execute(owners, stop_proof=proof)
        self.server.action_service.stop_timeout = .05
        self.bind()
        self.assertTrue(self.submit(owners=owners, lease_ms=30000)["ok"])
        self.assertTrue(self.owners["arm"].started.wait(2))

    def report_fault(self, n, status="unknown"):
        arm = self.owners["arm"]
        self.assertTrue(wait_for(lambda: len(arm.commands) == n, timeout=5), self.diagnostics())
        cid = arm.commands[-1].command_id
        self.assertTrue(wait_for(lambda: self.server.action_ledger.get(cid).result(1).status == "accepted"))
        self.server.action_dispatcher.report(cid, OwnerBinding("arm", 1), status,
                                             reason_code="owner_interrupted").result(1)
        return cid

    def test_retry_same_goal_then_success(self):
        self.start_goal()
        first = self.report_fault(1)
        arm = self.owners["arm"]
        self.assertTrue(wait_for(lambda: len(arm.commands) == 2, timeout=5), self.diagnostics())
        second = self.succeed()
        self.assertNotEqual(first, second)
        self.assertEqual(len({cmd.goal_id for cmd in arm.commands}), 1)
        self.assertEqual(arm.commands[0].params, arm.commands[1].params)
        self.assertTrue(wait_for(lambda: self.c.journal.snapshot()["feedback"] is not None, timeout=5), self.diagnostics())
        self.assertEqual(self.c.journal.snapshot()["feedback"]["status"], "succeeded")
        self.assertEqual(self.server.action_ledger.get(first).result(1).status, "unknown")
        self.assertFalse(self.s.status()["blocked"])

    def test_bounded_retries_then_single_replan_feedback(self):
        self.start_goal()
        for n in range(1, 4):
            self.report_fault(n)
        self.assertTrue(wait_for(lambda: self.c.journal.snapshot()["feedback"] is not None, timeout=5), self.diagnostics())
        fact = self.c.journal.snapshot()["feedback"]
        self.assertEqual((fact["status"], fact["reason_code"]), ("failed", "action_replan_required"))
        report = fact["details"]["action_recovery"]
        self.assertEqual(report["retry_count"], 2)
        self.assertEqual(report["robot_state"], {"summary": None, "language": "en"})
        self.assertTrue(self.c.state()["execution"]["stop_proven"])
        self.assertEqual(len(self.owners["arm"].commands), 3)
        self.assertEqual(len(self.c.journal.snapshot()["goal_summaries"]), 1)
        calls = []
        def ack(connection, channel, method, payload, **kw):
            calls.append((channel, method, payload))
            return {"ok": True, "ex_session": payload["ex_session"], "acked_event_seq": payload["event_seq"]}, None
        with patch.object(self.m, "request_connection", side_effect=ack):
            self.c._drain_feedback()
        self.assertIn(("text", "decision.feedback", fact), calls)

    def test_wait_for_late_proof_no_blind_replay(self):
        self.start_goal(proof=False)
        cid = self.report_fault(1)
        self.assertTrue(wait_for(lambda: (self.s.status()["action_recovery"] or {}).get("outcome") == "waiting_for_stop", timeout=5), self.diagnostics())
        self.assertEqual(len(self.owners["arm"].commands), 1)
        self.assertFalse(self.s.status()["gate_open"])
        self.assertFalse(self.c.journal.snapshot()["goal_summaries"])
        self.assertTrue(wait_for(lambda: any(f["reason_code"] == "action_stop_pending" for f in self.c.journal.pending())))
        self.server.action_dispatcher.reconcile_stop(cid, OwnerBinding("arm", 1),
            StopEvidence(cid, True, "arm", cid)).result(1)
        self.assertTrue(wait_for(lambda: len(self.owners["arm"].commands) == 2, timeout=5), self.diagnostics())
        self.succeed()

    def test_operator_stop_prevents_retry_on_late_proof(self):
        self.start_goal(proof=False)
        cid = self.report_fault(1)
        self.assertTrue(wait_for(lambda: self.s.goals.reason == "action_recovery_pending"))
        self.s.request_stop("operator")
        self.server.action_dispatcher.reconcile_stop(cid, OwnerBinding("arm", 1),
            StopEvidence(cid, True, "arm", cid)).result(1)
        self.assertTrue(wait_for(lambda: self.s.goals.phase == "idle"), self.diagnostics())
        self.assertEqual(len(self.owners["arm"].commands), 1)
        self.assertFalse(self.s.status()["gate_open"])

    def test_report_never_relays_model_telemetry_or_tools(self):
        from types import SimpleNamespace
        from astrbot_ex.core.decision.recovery_report import ReportJob, motion_claims
        import time
        job = ReportJob(None, 1, {}, {}, None, time.monotonic() + 5)
        for raw in ({"summary": "position_raw is 531"}, {"summary": "The arm has stopped.", "actions": []},
                    {"summary": "See robot://arm/telemetry"}, {"summary": "raw_ticks"}):
            backend = SimpleNamespace(epoch=1, request_step_json=lambda *a, **kw: raw)
            self.assertIsNone(job.generate(backend))
        self.assertEqual(motion_claims([{"values":{"arm.stopped":True}},
            {"reason":"stale","values":{"moving":True}}]), [{"stopped":True}])

    def test_other_owner_success_is_not_replayed(self):
        self.start_goal(owners=("arm", "camera"))
        self.succeed("camera")
        self.report_fault(1, "failed")
        self.assertTrue(wait_for(lambda: len(self.owners["arm"].commands) == 2, timeout=5), self.diagnostics())
        self.succeed()
        self.assertTrue(wait_for(lambda: self.s.goals.phase == "idle"), self.diagnostics())
        self.assertEqual(len(self.owners["camera"].commands), 1)
