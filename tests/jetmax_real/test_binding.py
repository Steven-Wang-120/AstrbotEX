"""S0 binding with transient B04 readings, the real owner contract, and an in-process model."""
from pathlib import Path
import hashlib
import json
import os
import shutil
import time

import pytest

from astrbot_ex.core.decision.backends.openai_json import OpenAIJsonBackend, OpenAIJsonConfig
from astrbot_ex.core.decision.backends.structured import StructuredBackend
from astrbot_ex.jetmax_language.binder import JetMaxBinder
from astrbot_ex.jetmax_language.registry import DEFAULT_ROOT, Registry
from astrbot_ex.jetmax_language.vlm_semantics import ground_params
from astrbot_ex.jetmax_language.models import StepProblem
from astrbot_ex.jetmax_language.live import LiveObservations

CONTROL = Path(os.environ.get("JETMAX_CONTROL_ROOT", Path(__file__).resolve().parents[3] / "control"))
MANIFEST = Path(os.environ.get("JETMAX_CONTROL_MANIFEST", CONTROL / "plugins/control/jetmax_joint/plugin.json"))
ARM = "jetmax_joint.arm_base.move_raw.v1"
PARAMS = {"target_raw":510, "duration_ms":250}
TEXT = "底座移动到 510 raw，用时 250 ms"
PROFILE = {"sensor_origin":"real", "action_limits":{ARM:{"target_raw":[400,600], "duration_ms":[100,1000]}},
           "arm_raw":{"tolerance_raw":5}}


def context(tmp_path, images=None):
    if not MANIFEST.is_file():
        pytest.skip("set JETMAX_CONTROL_ROOT or JETMAX_CONTROL_MANIFEST to the matching JetMax control checkout")
    registry = Registry.load(manifests=[MANIFEST])
    catalog = registry.freeze(PROFILE)
    stamp = time.monotonic_ns()
    ports = {"joint_base", *("camera" if k == "camera1" else k for k in images or {})}
    raw = {"session":"session", "generation":1, "received_monotonic_ns":dict.fromkeys(ports, stamp),
           "images":images or {}, "snapshot":{"sources":{
               port:{"status":"ok", "source_epoch":"epoch", "sensor_origin":"real"}
               for port in ports}, "joints":{"arm_base":{
                   "abi_status":"fields_valid","sensor_origin":"real","source_epoch":"epoch","session_id":"driver",
                   "feedback_valid":True,"source_feedback_valid":True, "estimated_receipt_monotonic_ns":stamp,
                   "position_raw":{"state":"measured","value":500,"unit":"raw"}}}}}
    raw["snapshot"]["cameras"] = {key:{"camera_id":key, "objects":[],
        "raw":{"available":True,"pairing":"unpaired","sha256":hashlib.sha256(image).hexdigest()}}
        for key,image in (images or {}).items()}
    provider = LiveObservations(lambda:raw)
    bundle = provider.read({"versions":catalog.versions, "max_age_ms":2000})
    return catalog, provider, bundle, raw


class Model(OpenAIJsonBackend):
    def __init__(self, action=None, state="candidate"):
        super().__init__(OpenAIJsonConfig(model="Qwen/Qwen3-VL-8B-Instruct"))
        self.reply = {"state":state,"action":action}
        self.calls = []

    def request_step_json(self, messages, schema, *, epoch, max_request_bytes, check_frame):
        check_frame()
        self.calls.append((messages,schema))
        return self.reply


def test_five_states_and_source_versions(tmp_path):
    catalog, provider, bundle, raw = context(tmp_path)
    model = Model({"action_id":ARM,"params":PARAMS})
    binder = JetMaxBinder(catalog, model, asset_store=provider)
    bound = binder.bind(TEXT, bundle)
    assert bound["state"] == "bound" and bound["params"] == PARAMS
    assert bound["versions"] == catalog.versions and "bundle_id" not in bound
    assert any(item.get("text_span") for item in bound["evidence_refs"])
    projection = model.calls[0][0][1]["content"][0]["text"]
    assert "success_policy" not in projection and "tolerance_raw" not in projection
    for state in ("need_intent", "wait_observation", "unsupported"):
        model.reply = {"state":state,"action":None}
        result = binder.bind(TEXT,bundle)
        assert (result["state"],result["params"]) == (state,None)
    model.reply = {"state":"candidate","action":{"action_id":ARM,"params":dict(PARAMS,target_raw=501)}}
    assert binder.bind(TEXT,bundle)["state"] == "need_intent"
    model.reply["action"]["params"] = {"target_raw":660,"duration_ms":250}
    assert binder.bind("底座转到 660 raw 用时 250 ms",bundle)["state"] == "rejected"
    model.reply = {"state":"candidate","action":{"action_id":"invented","params":{}}}
    assert binder.bind(TEXT,bundle)["state"] == "unsupported"
    model.cancel()
    assert binder.bind(TEXT,bundle,expected_epoch=0)["reason"] == "backend_epoch_or_mode_invalid"
    assert model.calls


def test_relative_raw_uses_only_fresh_measured_value(tmp_path):
    catalog, provider, bundle, raw = context(tmp_path)
    binder = JetMaxBinder(catalog, Model({"action_id":ARM,"params":{"delta_raw":10,"duration_ms":250}}),
                          asset_store=provider)
    text = "底座相对增加 10 raw，用时 250 ms"
    assert binder.bind(text,bundle)["params"] == PARAMS
    raw["snapshot"]["joints"]["arm_base"]["position_raw"]["state"] = "commanded"
    wrong = provider.read()
    assert binder.bind(text,wrong)["state"] == "wait_observation"
    raw["snapshot"]["sources"]["joint_base"]["source_epoch"] = "new-epoch"
    assert binder.bind(text,bundle)["state"] == "wait_observation"


def test_structured_no_model_binding_and_missing_destination(tmp_path):
    catalog, provider, bundle, raw = context(tmp_path)
    backend = StructuredBackend()
    binder = JetMaxBinder(catalog, backend, asset_store=provider)
    result = binder.bind(TEXT, bundle, structured_action={"action_id":ARM,"params":PARAMS})
    assert result["state"] == "bound" and result["evidence_refs"][0]["source"] == "structured_action"
    result = binder.bind("放下", bundle, structured_action={"action_id":"jetmax_basic_actions.place.v1","params":{}})
    assert result["state"] == "need_intent" and result["params"] is None
    assert binder.bind(TEXT, bundle)["reason"] == "structured_action_required"
    backend.cancel()
    assert binder.bind(TEXT, bundle, expected_epoch=0)["state"] == "rejected"


def test_a_verifies_posterior_only_and_keeps_missing_data_unknown(tmp_path):
    catalog, provider, bundle, raw = context(tmp_path)
    backend = Model({"action_id":ARM, "params":PARAMS})
    binder = JetMaxBinder(catalog,backend,asset_store=provider)
    binding = binder.bind(TEXT, bundle)
    backend.calls.clear()
    backend.reply = {"verdict":"pass"}
    result = binder.verify_step(ARM,bundle,numeric_evidence={})
    assert result["verdict"] == "unknown" and not backend.calls
    stamp = time.monotonic_ns()
    raw["received_monotonic_ns"]["joint_base"] = stamp
    raw["snapshot"]["joints"]["arm_base"]["estimated_receipt_monotonic_ns"] = stamp
    posterior = provider.after(bundle,"terminal",stamp,["joint_base"])
    checks = {"terminal_event_id":"terminal","checks":{"fresh_joint_measurement":True,"target_within_tolerance":True}}
    assert binder.verify_step(ARM,posterior,numeric_evidence={})["verdict"] == "unknown"
    assert binder.verify_step(ARM,posterior,numeric_evidence=checks, binding=binding)["verdict"] == "pass"
    checks["checks"]["target_within_tolerance"] = False
    assert binder.verify_step(ARM,posterior,numeric_evidence=checks, binding=binding)["verdict"] == "fail"
    checks["terminal_event_id"] = "different-event"
    assert binder.verify_step(ARM,posterior,numeric_evidence=checks, binding=binding)["verdict"] == "unknown"
    assert len(backend.calls) == 1


def test_decimal_axis_sign_and_unit_isolation():
    params = {"vx_m_s":0.2,"vy_m_s":-0.1,"wz_rad_s":0.4}
    units = {"vx_m_s":"m/s","vy_m_s":"m/s","wz_rad_s":"rad/s"}
    assert len(ground_params("x=0.2 m/s, y=-0.1 m/s, w=0.4 rad/s",params,units)) == 3
    for text in ("y=0.2 m/s, x=-0.1 m/s, w=0.4 rad/s", "x=0.2 m, y=-0.1 m/s, w=0.4 rad/s",
                 "x=0.2 m/s, y=0.1 m/s, w=0.4 rad/s"):
        with pytest.raises(StepProblem):
            ground_params(text,params,units)


def test_action_camera_color_and_negation_are_not_model_decisions(tmp_path):
    from astrbot_ex.jetmax_language.vlm_semantics import model_summary, resolve_object

    catalog, provider, bundle, raw = context(tmp_path)
    model = Model({"action_id":ARM,"params":PARAMS})
    binder = JetMaxBinder(catalog,model,asset_store=provider)
    for text in ("不要把底座移动到 510 raw，用时 250 ms", "stop, move base to 510 raw within 250 ms",
                 "底座移动到 1,510 raw 用时 250 ms"):
        assert binder.bind(text,bundle)["state"] != "bound"
    assert not model.calls
    assert binder.bind("肩部移动到 510 raw，用时 250 ms",bundle)["reason"] == "joint_not_explicit_or_mismatched"
    model.reply["action"]["params"] = {"delta_raw":10,"duration_ms":250}
    assert binder.bind("底座减少 10 raw用时 250 ms",bundle)["state"] == "need_intent"
    model.reply["action"]["params"]["delta_raw"] = -10
    assert binder.bind("底座减少 10 raw用时 250 ms",bundle)["params"]["target_raw"] == 490
    def camera(camera_id, color):
        ref = {"camera_id":camera_id,"source_epoch":"e","stream_id":camera_id,"frame_id":"f","object_id":"cup1"}
        return {"source_epoch":"e","objects":[{"target_ref":ref, "color":color,"label":"cup"}]}
    snapshot = {"cameras":{"camera1":camera("camera1","red"),"camera2":camera("camera2","blue")}}
    ref = snapshot["cameras"]["camera1"]["objects"][0]["target_ref"]
    for text in ("camera2 cup","blue cup","cup"):
        with pytest.raises(StepProblem):
            resolve_object(snapshot,ref,text)
    assert resolve_object(snapshot,ref,"red cup")["color"] == "red"
    assert model_summary(snapshot)["cameras"]["camera1"]["objects"][0]["color"] == "red"


def test_after_stop_requires_a_new_joint_sample(tmp_path):
    catalog, provider, _, raw = context(tmp_path)
    fence = raw["received_monotonic_ns"]["joint_base"] + 1
    bundle = provider.read({"after_chassis_stop_ns":fence,"stop_observed":True})
    binder = JetMaxBinder(catalog, StructuredBackend(), asset_store=provider)
    assert binder.bind(TEXT,bundle,structured_action={"action_id":ARM,"params":PARAMS})["state"] == "wait_observation"


def test_new_survey_action_and_declared_unit_bind_without_core_changes(tmp_path):
    key = "survey_fixture.sample_rate.v1"
    root = tmp_path / "resources"
    shutil.copytree(DEFAULT_ROOT, root)
    registry = json.loads((root / "registry.json").read_text())
    entry = dict(registry["actions"][0], action_id=key, owner_plugin="survey_fixture", resources=["survey.fixture"],
                 units={"rate_hz":"Hz"}, preconditions=[], schema_ref="actions/primitives/survey.json",
                 ros_adapter={"kind":"topic","port_id":"sample","topic_type":"std_msgs/msg/Int32",
                              "default_endpoint":"/survey/sample"})
    schema = {"type":"object","properties":{"rate_hz":{"type":"integer","minimum":1,"maximum":10}},
              "required":["rate_hz"], "additionalProperties":False}
    (root / entry["schema_ref"]).write_text(json.dumps(schema))
    registry["resources"].append("survey.fixture")
    registry["actions"].append(entry)
    (root / "registry.json").write_text(json.dumps(registry))
    owner = {"id":"survey_fixture", "provides":["action_owner"], "action_api_version":2,
             "actions":[{"action_id":key,"resources":["survey.fixture"], "operations":["start"],"schema":schema,
                         "description":"Sample at a requested frequency."}],
             "ros2":{"ports":[{"id":"sample","direction":"publish","message_types":["std_msgs/msg/Int32"],
                               "default_topic":"/survey/sample","execution_lane":"control","requires_runtime_running":True}]}}
    catalog = Registry.load(root,[owner]).freeze({"action_limits":{key:{"rate_hz":[1,10]}}})
    provider = LiveObservations(lambda:dict(session="survey",generation=1,snapshot={"sources":{}},received_monotonic_ns={},images={}))
    bundle = provider.read()
    binder = JetMaxBinder(catalog,Model({"action_id":key,"params":{"rate_hz":7}}),asset_store=provider)
    assert binder.bind("sample at 7 Hz",bundle)["params"] == {"rate_hz":7}
    assert binder.bind("sample at 7 m/s",bundle)["state"] == "need_intent"


def test_joint_epoch_changed_during_inference_rejects_reply(tmp_path):
    catalog, provider, bundle, raw = context(tmp_path)
    class Restarted(Model):
        def request_step_json(self, *args, **kwargs):
            reply = super().request_step_json(*args, **kwargs)
            raw["snapshot"]["sources"]["joint_base"]["source_epoch"] = "restarted"
            return reply
    binder = JetMaxBinder(catalog,Restarted({"action_id":ARM,"params":PARAMS}),asset_store=provider)
    assert binder.bind(TEXT,bundle)["state"] == "wait_observation"


@pytest.mark.parametrize("change", ["fresh", "offline", "restart"])
def test_slow_absolute_model_uses_new_local_receipt(tmp_path, change):
    from astrbot_ex.jetmax_language.step import JetMaxStep
    catalog, provider, original, raw = context(tmp_path)
    stamp = raw["received_monotonic_ns"]["joint_base"]
    now = [stamp]
    provider.clock = lambda: now[0]
    raw["snapshot"]["sources"]["joint_base"]["fresh_limit_ms"] = 150

    class Slow(Model):
        def request_step_json(self, messages, schema, **kwargs):
            assert not any(part["type"] == "image_url" for part in messages[1]["content"])
            now[0] += 1_500_000_000
            if change != "offline":
                raw["received_monotonic_ns"]["joint_base"] = now[0]
                raw["snapshot"]["joints"]["arm_base"]["estimated_receipt_monotonic_ns"] = now[0]
            if change == "restart":
                raw["snapshot"]["joints"]["arm_base"]["session_id"] = "new"
            return super().request_step_json(messages, schema, **kwargs)

    raw["images"]["camera1"] = b"unavailable"  # No dependency on an unrelated lost camera.
    work = JetMaxStep.capture(catalog, Slow({"action_id": ARM, "params": PARAMS}), provider, "C", text=TEXT)
    old = work.reading
    result = work.bind(TEXT)
    if change == "fresh":
        assert result["state"] == "bound", result
        assert old.receipts["joint_base"] == stamp and work.reading.receipts["joint_base"] == now[0]
        work.binder_recheck(result)
    else:
        assert result["state"] == "wait_observation", result


@pytest.mark.parametrize("angle,expected", [(10,"bound"), (83,"bound"), (9,"rejected"), (84,"rejected")])
def test_gripper_absolute_needs_no_measured_angle(tmp_path, angle, expected):
    from astrbot_ex.jetmax_language.step import JetMaxStep
    _, provider, _, raw = context(tmp_path)
    action = "jetmax_joint.gripper.set_angle.v1"
    profile = {"sensor_origin":"real","action_limits":{action:{"target_deg":[10,83],"delta_deg":[-73,73]}}}
    catalog = Registry.load(manifests=[MANIFEST]).freeze(profile)
    raw["snapshot"]["sources"]["joint_gripper"] = raw["snapshot"]["sources"].pop("joint_base")
    raw["received_monotonic_ns"]["joint_gripper"] = raw["received_monotonic_ns"].pop("joint_base")
    raw["snapshot"]["joints"] = {"gripper":{"abi_status":"fields_valid","sensor_origin":"real",
        "source_epoch":"epoch","session_id":"driver","feedback_valid":False}}
    work = JetMaxStep.capture(catalog, Model({"action_id":action,"params":{"mode":"absolute","target_deg":angle}}),
                              provider, "C")
    result = work.bind(f"夹爪调到 {angle} 度")
    assert result["state"] == expected, result
    if expected == "bound":
        work.binder_recheck(result)
