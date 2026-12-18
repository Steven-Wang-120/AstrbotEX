"""No serial device, camera, inference server or ROS installation required."""
import base64
import copy
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
import time

import cv2
import numpy as np
import pytest

from astrbot_ex.fixed_wrist import active_cameras, capture_cameras, digest
from astrbot_ex.fixed_wrist.bridge import ReadingSource, accept, boot_id
from astrbot_ex.fixed_wrist.machine import update
from astrbot_ex.fixed_wrist.onboard import execute, plan, travel
from astrbot_ex.fixed_wrist.planner import Planner
from astrbot_ex.fixed_wrist.station import observe
from astrbot_ex.jetmax_language.live import LiveObservations
from astrbot_ex.jetmax_language.models import ObservationUnavailable, StepProblem
from astrbot_ex.jetmax_language.pick_target import candidates, choose, reidentify
from astrbot_ex.jetmax_language.registry import Registry, DEFAULT_ROOT
from astrbot_ex.jetmax_language.step import JetMaxStep


@pytest.fixture
def profile():
    return json.loads((Path(__file__).resolve().parents[2] / "deploy/fixed_wrist/real.json").read_text())


def test_settings_cannot_authorize_or_invent_wrist_calibration(profile):
    p = profile["fixed_wrist"]
    assert active_cameras(p) == ("camera1",)
    assert capture_cameras(p) == ("camera1", "camera2")
    opts = dict(revision=digest(profile), vision_mode="dual_camera", extra_deg=2, lift_mm=36)
    with pytest.raises(ValueError, match="wrist_calibration_missing"):
        update(profile, opts)
    update(profile, dict(opts, vision_mode="gemini_only"))
    assert capture_cameras(p) == ("camera1",)
    assert p["mode"] == "observe" and not p["capture_timing_verified"]
    assert profile["lift_profiles"]["table"] == [.015, .036]
    with pytest.raises(ValueError, match="profile_changed"):
        update(profile, opts)
    with pytest.raises(ValueError, match="exposure_time_unverified"):
        Planner(p)


def packet(profile, *, segmented=True, valid=True):
    p = profile["fixed_wrist"]
    p.update(T_turntable_rgb=[[1,0,0,.2],[0,-1,0,0],[0,0,-1,.5],[0,0,0,1]],
             table_plane=[0,0,1,0], capture_timing_verified=True)
    intr = dict(width=160, height=120, fx=416, fy=416, cx=80, cy=60, model="NONE", coeff=[0]*5)
    identity = dict(camera_id="camera1", stream_id="rgb", source_epoch="start", frame_id="one")
    image = np.zeros((120,160,3), np.uint8)
    image[23:98,50:111] = (150,15,120)
    mask = (image[:,:,0] > 0).astype(np.uint8)
    depth = np.full(mask.shape, 503, np.uint16)
    depth[mask == 1] = 419 if valid else 0
    depth[48,64] = 860
    jpeg = cv2.imencode(".jpg", image)[1].tobytes()
    def png(a):
        return base64.b64encode(cv2.imencode(".png", a)[1]).decode()
    frame = dict(origin="nano", boot=boot_id(), identity=identity, depth_key=identity,
                 captured_ns=time.monotonic_ns(), driver="fixture", validated_exposure=True,
                 device=p["camera_serial"], raw=[p["raw_at_zero"][0],414,534], intrinsics=intr,
                 sha256=hashlib.sha256(jpeg).hexdigest(), jpeg=base64.b64encode(jpeg).decode(),
                 depth_png_mm=png(depth))
    obj = dict(class_name="unknown", role="target", color="purple", model="general",
               bbox_xyxy=[50,23,111,98], target_ref=dict(identity, object_id="original"), mask_png=png(mask))
    result = dict(identity=identity, sha256=frame["sha256"], models=p["model_hashes"],
                  objects=[obj] if segmented else [])
    return frame, observe(frame, result, profile)


class Frames:
    current = []
    def snapshot(self, names):
        return self.current

    def ingest(self, name, data, **kwargs):
        self.current = [dict(data=data, health={"status":"ok"}, source_epoch=kwargs["source_epoch"],
                             observation_id="registered")]


def source(directory, profile, **opts):
    frame, result = packet(profile, **opts)
    accept(directory, frame, result)
    bridge = ReadingSource(directory, profile["fixed_wrist"])
    world = dict(snapshot=dict(cameras={}, sources={}), session="ex", generation=1,
                 images={}, received_monotonic_ns={})
    observations = LiveObservations(lambda: bridge.merge(world))
    observations.fixed_wrist_age_ms = 1000
    observations.decision_frames = Frames()
    return observations


@pytest.mark.parametrize("segmented", [True, False])
def test_rgbd_to_numbered_binding_without_class_or_hue_gate(tmp_path, profile, segmented):
    src = source(tmp_path, profile, segmented=segmented)
    reading = src.read()
    item, = candidates(reading)
    assert item["number"] == 1 and item["model"] == ("general" if segmented else "depth")
    assert item["center_m"] == pytest.approx([.2,0,.042], abs=.002)
    assert item["projected_width_m"] == pytest.approx(.07, abs=.004)
    assert "camera2" not in reading.images
    catalog = Registry.load(manifests=[DEFAULT_ROOT / "manifests/jetmax_basic_actions.json"]).freeze(profile)
    calls = []
    def infer(messages, schema, **kwargs):
        kwargs["check_frame"]()
        parts = messages[1]["content"]
        calls.append([p["type"] for p in parts])
        assert json.loads(parts[0]["text"])["objects"][0]["class_name"] == "unknown"
        if len(calls) == 1 and segmented:
            return dict(action="inspect_image", number=0)
        return dict(action="grasp", number=1)
    model = SimpleNamespace(epoch=1, supports_instruction_input=lambda: True, request_step_json=infer)
    step = JetMaxStep.capture(catalog, model, src, "C")
    result = step.bind("把蓝色杯子抓起来")
    assert result["state"] == "bound", result
    assert result["params"]["target_ref"]["observation_id"] == "registered"
    assert calls == [["text"], ["text","text","image_url"]]
    step.binder_recheck(result)
    manual = SimpleNamespace(epoch=1, supports_instruction_input=lambda: True, structured_only=True)
    assert JetMaxStep.capture(catalog, manual, src, "C").bind("抓取 #1")["state"] == "bound"


def test_stale_reused_or_unmeasurable_candidates(tmp_path, profile):
    src = source(tmp_path, profile)
    old = src.read()
    item, = candidates(old)
    now = copy.deepcopy(old)
    row, = candidates(now)
    row["number"] = 7
    row["target_ref"]["object_id"] = "new"
    assert reidentify(old, now, item) is row
    now.snapshot["cameras"]["camera1"]["objects"].append(copy.deepcopy(row))
    with pytest.raises(StepProblem, match="ambiguous"):
        reidentify(old, now, item)
    now.generation += 1
    with pytest.raises(StepProblem, match="session_changed"):
        reidentify(old, now, item)
    src.clock = lambda: old.receipts["yolo_json"] + 1_001_000_000
    with pytest.raises(ObservationUnavailable, match="source_stale"):
        src.check_source(old, "yolo_json")
    bad = source(tmp_path, profile, valid=False).read()
    broken, = candidates(bad)
    assert broken["geometry_error"] == "depth_support_insufficient"
    with pytest.raises(StepProblem, match="valid_depth_required"):
        reidentify(bad, bad, broken)


@pytest.mark.parametrize("action,number,reason", [("grasp",8,"unknown_candidate_number"),
    ("grasp", True, "invalid_target_decision"), ("need_intent",0,"ambiguous_scene")])
def test_model_cannot_invent_a_candidate(tmp_path, profile, action, number, reason):
    src = source(tmp_path, profile)
    binder = SimpleNamespace(observations=src, catalog=SimpleNamespace(profile=profile),
                             _identity=lambda *a: None, backend=SimpleNamespace(
                                 request_step_json=lambda *a, **kw: dict(action=action, number=number)))
    with pytest.raises(StepProblem, match=reason):
        choose(binder, "蓝色杯子", src.read(), 1)


def test_one_plan_per_leg_and_tolerance(profile):
    p = profile["fixed_wrist"]
    planner = Planner(dict(p, capture_timing_verified=True))
    pose = np.array([.2, 0, .042])
    route = plan(planner, [505,414,534], [("descend", pose)])
    assert ("arm_elbow_move", dict(target_raw=606, duration_ms=4000)) in route[0][2]
    raw = [505,414,534]
    for residual in range(1,5):
        goal = dict(target_raw=534+residual)
        travel(SimpleNamespace(planner=planner, p=p), None, ({},None,raw),
               [("small",planner.tcp(raw),[("arm_elbow_move",goal)])])


@pytest.mark.parametrize("contact,extra,width,expected", [
    (True,1,.068,[10,63,64]), (True,2,.068,[10,63,65]), (True,2,.023,[10,83]),
    (None,1,.068,[10,63]), (False,1,.068,None), ("missing",1,.068,None)])
def test_before_lift_once_and_no_false_load_claim(profile, contact, extra, width, expected):
    p = profile["fixed_wrist"]
    p.update(capture_timing_verified=True, contact_extra_deg=extra, hold_s=.01)
    planner = Planner(p)
    obj = dict(target_ref={"object_id":"initial"}, role="target", center_m=[.2,0,.042],
               projected_width_m=width, pad_contact=contact)
    base = dict(driver="fixture", identity={"source_epoch":"start"}, objects=[obj])
    raw, pwm, phases = [505,414,534], [], []
    def send(job, phase, port, goal, rows):
        phases.append(phase)
        if port == "gripper_move":
            pwm.append(goal["target_deg"])
        else:
            raw[["arm_base_move","arm_shoulder_move","arm_elbow_move"].index(port)] = goal["target_raw"]
        seen = [dict(obj, target_ref={"object_id":"reassigned"})] if phase=="close" and contact!="missing" else []
        return dict(base, objects=seen), None, raw
    from threading import Event
    owner = SimpleNamespace(p=p, planner=planner, handoffs={}, guard=lambda: None,
        sample=lambda job, preopen: (base,None,raw), send=send, events=phases, cameras=("camera1",),
        initial=SimpleNamespace(snapshot={"fixed_wrist":{"camera1":base}}, session="ex", generation=1))
    job = SimpleNamespace(access={"scope":["client"]}, canceled=Event(), check=lambda:None)
    args = (owner, job, "grasp", {"target_ref":obj["target_ref"]})
    if expected is None:
        with pytest.raises(ValueError, match="visible_pad_gap|pickup_empty_or_ambiguous"):
            execute(*args)
        assert "lift" not in phases and "prelift" not in phases
    else:
        result = execute(*args)
        assert pwm == expected
        assert result["lift_completed"] and result["grasp_assumed"] and not result["grasp_verified"]


def test_chat_completions_image_fallback_uses_frozen_image_then_new_measurement(tmp_path, profile):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    from astrbot_ex.core.decision.backends.openai_json import OpenAIJsonBackend, OpenAIJsonConfig
    from astrbot_ex.core.decision.ranked_backend import RankedBackend

    src = source(tmp_path, profile)
    catalog = Registry.load(manifests=[DEFAULT_ROOT / "manifests/jetmax_basic_actions.json"]).freeze(profile)
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append(body)
            if len(calls) == 1:
                decision = dict(action="inspect_image", number=0)
                # Simulate a newer exposure arriving while the model is deciding.
                frame, result = packet(profile)
                frame["identity"]["frame_id"] = "two"
                result["objects"][0]["target_ref"].update(frame_id="two", object_id="new")
                accept(tmp_path, frame, result)
            else:
                decision = dict(action="grasp", number=1)
            output = json.dumps({"choices":[{"finish_reason":"stop","message":{
                "role":"assistant","content":json.dumps(decision)}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(output)))
            self.end_headers()
            self.wfile.write(output)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        t = Thread(target=server.serve_forever, kwargs={"poll_interval":.02}, daemon=True)
        t.start()
        client = OpenAIJsonBackend(OpenAIJsonConfig(base_url=f"http://127.0.0.1:{server.server_port}/v1",
                                   model="fixture-vl", reasoning_effort="high"))
        backend = RankedBackend([({"source":"fixture"}, client)])
        try:
            step = JetMaxStep.capture(catalog, backend, src, "C")
            original_rgb = step.reading.images["camera1"]
            result = step.bind("把蓝色杯子抓起来")
            assert result["state"] == "bound", result
            assert result["params"]["target_ref"]["frame_id"] == "two"
            assert result["evidence_refs"][-1]["frame"] == "one"
            assert len(calls) == 2 and all(row["reasoning_effort"] == "high" for row in calls)
            assert len(calls[0]["messages"][1]["content"]) == 1
            url = calls[1]["messages"][1]["content"][-1]["image_url"]["url"]
            assert base64.b64decode(url.split(",")[1]) == original_rgb
        finally:
            server.shutdown()
            t.join(2)
            backend.close()
