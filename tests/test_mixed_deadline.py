import unittest
from types import SimpleNamespace
from unittest.mock import patch
from astrbot_ex.core.actions.ledger import OwnerBinding
from astrbot_ex.core.step_input import parse_injection_batch
from tests.test_decision_service import wait_for
from tests.test_upper_control_e2e import upper_batch
from tests.wiring_fixture import WiringFixture

class MixedEntryTests(WiringFixture):
    def configure(self):
        self.execute()
        backend=self.s.backend
        backend.primitive_only=backend.text_action_only=True
        backend.config=SimpleNamespace(model="fixture")
        backend.bind_actions=lambda *_:[{"action_id":"arm.move.v1","params":{"meters":2}}]
        self.bind()
    def batch(self):
        batch=upper_batch(["One motion"])
        batch["ex_session"]=self.s.goals.ex_session
        return self.s.submit_instruction(parse_injection_batch(batch))
    def finished(self,n):
        self.assertTrue(wait_for(lambda:len(self.owners["arm"].commands)==n),self.diagnostics())
        cmd=self.owners["arm"].commands[-1]
        self.assertTrue(wait_for(lambda:self.server.action_ledger.get(cmd.command_id).result(1).status=="accepted"))
        self.server.action_dispatcher.report(cmd.command_id,OwnerBinding("arm",1),"succeeded").result(1)
        self.assertTrue(wait_for(lambda:self.s.goals.phase=="idle"),self.diagnostics())
    def test_task_then_upper_then_task(self):
        self.configure()
        result=self.submit()
        self.assertTrue(result["ok"],result)
        self.finished(1)
        self.assertTrue(wait_for(lambda:any(r["goal_id"]=="goal-1" for r in self.c.journal.snapshot()["goal_summaries"])))
        self.assertIn(self.batch()["phase"],{"injected","received"})
        self.finished(2)
        self.assertTrue(wait_for(lambda:self.s.primitives.phase=="completed"))
        self.bind(2,turn_id="turn2")
        result=self.submit(3)
        self.assertTrue(result["ok"],result)
        self.finished(3)
    def test_renewals_cannot_extend_deadline_and_other_source_can_follow(self):
        self.configure()
        result=self.submit(lease_ms=600000)
        self.assertTrue(result["ok"],result)
        self.assertTrue(self.owners["arm"].started.wait(2),self.diagnostics())
        goal=self.s.goals.active
        end=goal.hard_deadline_ns
        with patch.object(self.s.goals,"_clock",return_value=end-1):
            self.s.renew_goal({"schema_version":1,"request_id":"renew-late","ex_session":self.s.goals.ex_session,
                "goal_id":"goal-1","goal_revision":goal.revision,"lease_ms":600000})
            self.assertEqual(self.s.goals.active.expires_ns,end)
        with patch.object(self.s.goals,"_clock",return_value=end):
            self.s.tick()
            self.assertTrue(wait_for(lambda:self.s.goals.phase=="idle"),self.diagnostics())
        facts=self.c.journal.snapshot()["goal_summaries"]
        self.assertTrue(any(f["reason_code"]=="goal_attempt_timeout" for f in facts),facts)
        self.assertIn(self.batch()["phase"],{"injected","received"})
        self.finished(2)
