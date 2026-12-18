from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
import json
import threading
import unittest

import pytest

from astrbot_ex.core.actions.ledger import ActionLedger, OwnerBinding
from astrbot_ex.core.decision.backends.structured import StructuredBackend
from astrbot_ex.core.decision.config import DecisionConfigStore
from astrbot_ex.core.step_input import TrustedControlContext
from astrbot_ex.jetmax_control_wiring import ExecutionAdapter
from astrbot_ex.jetmax_language.runtime import Runtime
from tests import test_decision_service as framework
from tests.test_action_ledger import command, BINDING
from .test_binding import context, Model, ARM, PARAMS, TEXT


class FrameworkDispatch(unittest.TestCase):
    setUp = framework.DecisionServiceTests.setUp
    tearDown = framework.DecisionServiceTests.tearDown
    create = framework.DecisionServiceTests.create

    def test_registered_actor_and_real_parent_ledger(self):
        service = self.create(backend=StructuredBackend())
        runtime = Runtime.__new__(Runtime)
        runtime.decision, runtime.ledger = service, self.ledger
        calls = []
        binding = dict(action_id="arm.move.v1", params={"meters":3})
        runtime.start("execution", "step", service.goals.ex_session, "move", binding, lambda:calls.append(1))
        self.assertTrue(framework.wait_for(lambda:len(self.plugins["arm"].commands)==1), service.status())
        cmd = self.plugins["arm"].commands[0].to_dict()
        self.assertEqual(cmd["params"], binding["params"])
        self.assertEqual(cmd["goal_id"], "goal-execution")
        self.assertTrue(framework.wait_for(lambda:runtime.facts("execution")[0]["status"]=="accepted"))
        self.dispatcher.report(cmd["command_id"], OwnerBinding("arm",1), "succeeded").result(1)
        self.assertTrue(framework.wait_for(lambda:service.goals.current()[0] is None))
        row, = runtime.facts("execution")
        self.assertTrue(row["event_id"] and row["recorded_ns"] > 0)
        self.assertEqual((row["status"],row["held_resources"]),("succeeded",[]))
        self.assertGreaterEqual(len(calls),2)
        self.assertEqual(len(self.plugins["arm"].commands),1)


class Harness:
    def __init__(self, root, group="C", gate=True):
        self.cat, self.obs, _, self.raw = context(root)
        self.root = root
        self.gate, self.group = gate, group
        self.trust = TrustedControlContext("robot",("route",),"session")
        self.ledger = ActionLedger(root/"physical.sqlite")
        self.dispatches = []
        self.runtime = SimpleNamespace(catalog=lambda:self.cat, observations=self.obs, registry={},
            decision=SimpleNamespace(backend=Model({"action_id":ARM,"params":PARAMS})),
            project=lambda c,i,**kwargs:dict(execution_gate=self.gate, group=self.group,
                actions=[dict(action_id=ARM,readiness={"permitted":self.gate})]),
            facts=lambda exe:self.ledger.step_facts(exe,"goal-"+exe).result(1),
            cancel=lambda *args:None, start=self.start)
        self.open()

    def start(self, exe, step, session, text, binding, guard):
        guard()
        self.dispatches.append(exe)
        parent = replace(command("parent"), goal_id="goal-"+exe)
        self.ledger.admit(parent, ["arm"], BINDING, task_id=exe).result()
        self.ledger.report("parent", BINDING, "accepted").result()

    def open(self):
        self.adapter = ExecutionAdapter(self.root,lambda peer:self.trust,self.runtime)

    def request(self, method, *, caller="caller", peer="peer", **fields):
        msg = dict(schema_version=2, request_id="rid", caller_ref=caller,ex_session=self.trust.ex_session,**fields)
        return self.adapter.handle(peer,"jetmax.execution."+method,msg,None)[0]

    def submit(self, text=TEXT):
        return self.request("submit",steps=[{"text":text}],catalog_version=self.cat.catalog_version,
                            prompt_version=self.cat.prompt_version)

    def close(self):
        self.adapter.close()
        self.ledger.close()


def test_assessment_preserves_physical_terminal_and_fences_restart(tmp_path):
    h=Harness(tmp_path)
    try:
        exe = h.submit()["data"]["execution_ref"]
        assert framework.wait_for(lambda:h.runtime.facts(exe) and h.runtime.facts(exe)[0]["status"]=="accepted")
        h.ledger.report("parent",BINDING,"unknown").result()
        current = h.request("get",execution_ref=exe)["data"]
        assert current["state"]=="waiting_assessment" and current["resource_state"]==["arm"]
        assess = dict(execution_ref=exe,step_ref=current["current_step_ref"],terminal_event_id=current["terminal_event_id"],
                      verdict="success",reason="operator assessment",evidence_refs=[current["terminal_event_id"]])
        for override in ({"step_ref":"other"},{"terminal_event_id":"old"},{"caller":"foreign"},{"peer":"another"},
                         {"evidence_refs":["foreign"]}):
            assert not h.request("assess",**(assess|override))["ok"]
        assert h.request("assess",**assess)["data"]["physical"]["status"]=="unknown"
        h.adapter.close()
        h.open()
        assert h.submit()["data"]["idempotent_replay"]
        assert h.submit("new text")["error"]["code"]=="request_content_conflict"
        after=h.request("get",execution_ref=exe)["data"]
        assert after["terminal_event_id"]==current["terminal_event_id"] and after["resource_state"]==["arm"]
        h.trust=TrustedControlContext("robot",("route",),"new-session")
        assert h.request("assess",**assess)["error"]["code"]=="execution_session_changed"
        assert h.dispatches==[exe]
    finally:
        h.close()


def test_gate_and_cancel_during_model_wait(tmp_path):
    h=Harness(tmp_path,gate=False)
    resume=threading.Event()
    entered=threading.Event()
    try:
        assert h.submit()["data"]["state"]=="blocked" and h.dispatches==[]
        h.gate=True
        original=h.runtime.decision.backend.request_step_json
        def park(*a,**kw):
            entered.set()
            assert resume.wait(3)
            return original(*a,**kw)
        h.runtime.decision.backend.request_step_json=park
        response=h.request("submit",caller="second",steps=[{"text":TEXT}],catalog_version=h.cat.catalog_version,
                           prompt_version=h.cat.prompt_version)
        exe=response["data"]["execution_ref"]
        assert entered.wait(2)
        assert h.request("cancel",caller="second",execution_ref=exe,reason="cancel")["data"]["cancel_requested"]
        resume.set()
    finally:
        resume.set()
        h.close()
    assert h.dispatches==[]


def test_automatic_a_verification_without_a_get(tmp_path):
    h=Harness(tmp_path,group="A")
    try:
        exe=h.submit()["data"]["execution_ref"]
        assert framework.wait_for(lambda:h.runtime.facts(exe) and h.runtime.facts(exe)[0]["status"]=="accepted")
        h.ledger.report("parent",BINDING,"succeeded").result()
        db=h.adapter.db()
        try:
            assert framework.wait_for(lambda:db.execute("SELECT state FROM steps WHERE id=?",(exe,)).fetchone()[0]=="assessed")
        finally:
            db.close()
        data=h.request("get",execution_ref=exe)["data"]
        assert data["assessment"]["verdict"]=="unknown" and data["assessment"]["terminal_event_id"]==data["terminal_event_id"]
    finally:
        h.close()


def test_existing_main_config_keeps_json_object_format(tmp_path):
    store=DecisionConfigStore(tmp_path,"ex")
    old=store.defaults()
    del old["openai_json"]["response_format"]
    store.path.parent.mkdir(parents=True,exist_ok=True)
    store.path.write_text(json.dumps(dict(schema_version=2,revision=7,config=old)))
    loaded=DecisionConfigStore(tmp_path,"ex")
    assert loaded.revision==7 and loaded.saved["openai_json"]["response_format"]=="json_object"



def test_arm_handoff_requires_measured_sources_after_drive(tmp_path):
    h=Harness(tmp_path,gate=False)
    try:
        new=lambda caller:h.request("submit",caller=caller,steps=[{"text":TEXT}],catalog_version=h.cat.catalog_version,
                                     prompt_version=h.cat.prompt_version)["data"]["execution_ref"]
        nav,arm=new("nav"),new("arm")
        h.adapter.update(nav,"submitted",binding=dict(action_id="jetmax_navigation.navigate_to_pose.v1"))
        bound=dict(action_id=ARM,params=PARAMS)
        h.adapter.active[arm]=(SimpleNamespace(catalog=h.cat),bound)
        h.adapter.update(arm,"admitting",binding=bound)
        command=dict(goal_id="goal-"+arm,ex_session="session",owner="jetmax_joint",**bound)
        handoff=h.adapter.owner_context("jetmax_joint",command)["check_handoff"]
        with pytest.raises(ValueError,match="chassis_stop_unconfirmed"):
            handoff()
        stamp=h.raw["received_monotonic_ns"]["joint_base"]
        h.adapter.update(nav,"submitted",chassis_stopped_ns=stamp)
        with pytest.raises(LookupError,match="camera"):
            handoff()
        for port,joint in (("camera",None),("joint_shoulder","arm_shoulder"),("joint_elbow","arm_elbow"),("joint_gripper","gripper")):
            h.raw["snapshot"]["sources"][port]=dict(h.raw["snapshot"]["sources"]["joint_base"])
            h.raw["received_monotonic_ns"][port]=stamp
            if joint:h.raw["snapshot"]["joints"][joint]=dict(h.raw["snapshot"]["joints"]["arm_base"])
        from .test_search import jpeg
        import hashlib
        picture=jpeg(1)
        h.raw["images"]["camera1"]=picture
        h.raw["snapshot"]["cameras"]["camera1"]={"raw":{"sha256":hashlib.sha256(picture).hexdigest()}}
        handoff()
    finally:
        h.close()
