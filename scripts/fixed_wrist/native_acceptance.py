"""Local native-ROS acceptance. FakeBackend and a deterministic vision fixture only."""

import json
import os
from pathlib import Path
import shutil
import sys

sys.setswitchinterval(0.0001)
import multiprocessing
import threading
import time

import rclpy
import yaml
from rclpy.context import Context
from rclpy.executors import MultiThreadedExecutor

from astrbot_ex.core.api_server import build_server
from astrbot_ex.core.step_input import TrustedControlContext
from astrbot_ex.fixed_wrist.control import FixedWrist
from jetmax_joint_nodes.backends import FakeBackend
from jetmax_joint_nodes.nodes import JointNode
from jetmax_joint_nodes.session import SharedSession, JOINT_IDS
from astrbot_ex.core.decision.backends.structured import StructuredBackend
from tests.jetmax_real.test_fixed_wrist import Scene, JOINT_NAMES

domain = 182
if (
    os.environ.get("ROS_DOMAIN_ID") != str(domain)
    or os.environ.get("ROS_LOCALHOST_ONLY") != "1"
):
    raise RuntimeError("this acceptance requires a dedicated localhost domain")
root = Path(os.environ["RUN_ROOT"])
root.mkdir()
os.environ["ASTRBOTEX_DATA_DIR"] = str(root)
control = Path(os.environ["JETMAX_CONTROL_ROOT"]).resolve()
target = root / "plugins/control/jetmax_basic_actions"
shutil.copytree(control / "plugins/control/jetmax_basic_actions", target)
conf = json.loads((target / "config.json").read_text())
conf["enabled"] = True
conf["ros2"] = {
    "bindings": {
        p["id"]: {"enabled": True}
        for p in json.loads((target / "plugin.json").read_text())["ros2"]["ports"]
    }
}
(target / "config.json").write_text(json.dumps(conf))
onboard = os.environ.get("JETMAX_TEST_VISION_MODE") == "onboard"
if onboard or os.environ.get("JETMAX_TEST_VISION_MODE") == "gemini_only":
    manifest = target / "plugin.json"
    spec = json.loads(manifest.read_text())
    spec["observation_sources"]["fixed_wrist_targets"]["max_age_ms"] = 1000
    manifest.write_text(json.dumps(spec))
prof = root / "profiles/default"
prof.mkdir(parents=True)
(prof / "environments.json").write_text(
    json.dumps(dict(selected_mode="ros2", ros2=dict(domain_id=domain)))
)
from astrbot_ex.fixed_wrist.plan_link import StationPlans, serve

scene = Scene("gemini_only" if onboard else os.environ.get("JETMAX_TEST_VISION_MODE", "dual_camera"))
configs = {}
for name in ("approach", "grasp", "place"):
    aid = f"jetmax_basic_actions.{name}.v1"
    param = scene.job(name).command["params"]
    cfg = {k: v for k, v in param.items() if k != "target_ref"}
    cfg["timeout_ms"] = 20000 if name != "place" else None
    if name == "place":
        cfg.pop("timeout_ms")
    configs[name] = dict(params=dict(param, **cfg), aid=aid)
    scene.profile.setdefault("action_defaults", {})[aid] = cfg
    scene.profile.setdefault("action_limits", {})[aid] = {
        k: [v, v] for k, v in cfg.items() if type(v) in (int, float)
    }
    if name == "place":
        scene.profile["action_limits"][aid].update(
            {
                f"destination_pose.{key}": [-1.0, 1.0]
                for key in ("x_m", "y_m", "z_m", "yaw_rad")
            }
        )
if onboard:
    from astrbot_ex.fixed_wrist.planner import Planner
    scene.profile = json.loads(Path("deploy/fixed_wrist/real.json").read_text())
    scene.p = scene.profile["fixed_wrist"]
    scene.p.update(mode="commissioned", capture_timing_verified=True)
    if os.environ.get("JETMAX_TEST_FAST") == "1":
        scene.p.update(duration_ms=100, hold_s=.05)
    scene.planner = Planner(scene.p)
    configs.pop("approach")  # The single natural-language pick includes its own approach.
(prof / "jetmax_real.json").write_text(json.dumps(scene.profile))
FixedWrist.expected_backend = "fake"


def fake_driver(connection):
    ctx = Context()
    rclpy.init(context=ctx, domain_id=domain)
    executor = MultiThreadedExecutor(num_threads=8, context=ctx)
    hw = FakeBackend()
    hw.positions = {1:505, 2:414, 3:534} if onboard else dict.fromkeys((1, 2, 3), 500)
    fake = yaml.safe_load(
        (control / "ros2_ws/src/jetmax_joint_nodes/config/fake.yaml").read_text()
    )
    if onboard:
        # Retain FakeBackend only. Match the actual tolerances and timing as well
        # as the travel limits; the generic 2-raw fixture stalls on slow moves.
        settings = yaml.safe_load(Path("deploy/fixed_wrist/driver.yaml").read_text())
        for key in ("joints", "goal_margin_s", "poll_period_s", "feedback_max_age_s"):
            fake[key] = settings[key]
        assert fake["profile_kind"] == "fake"
    else:
        for name in JOINT_NAMES:
            fake["joints"][name]["limits"] = [300, 700]
    session = SharedSession(hw, fake, control_enabled=True)
    session.start()
    nodes = [JointNode(name, session, context=ctx) for name in JOINT_IDS]
    for node in nodes:
        executor.add_node(node)
    thread = threading.Thread(target=executor.spin, daemon=True)
    thread.start()
    try:
        while True:
            cmd = connection.recv()
            if cmd == "stop":
                break
            response = (
                {j: session.snapshot(j) for j in JOINT_IDS}
                if cmd == "snapshot"
                else hw.events.copy()
            )
            connection.send(response)
    finally:
        executor.shutdown()
        thread.join(4)
        for node in nodes:
            node.destroy_node()
        session.close()
        ctx.shutdown()


fixture_link, child_link = multiprocessing.Pipe()
driver = multiprocessing.get_context("fork").Process(
    target=fake_driver, args=(child_link,)
)
driver.daemon = True
driver.start()
child_link.close()
fixture_lock = threading.Lock()


def driver_read(key):
    with fixture_lock:
        fixture_link.send(key)
        if not fixture_link.poll(3):
            raise TimeoutError("fake driver")
        return fixture_link.recv()


server = build_server("127.0.0.1", 0, 40)


bound_frames = {}


def observation():
    stamp = time.monotonic_ns()
    state = driver_read("snapshot")
    scene.raw = [state[j]["position_raw"] for j in JOINT_NAMES]
    angle = state["gripper"]["last_written_deg"]
    if angle == angle:
        scene.angle = angle
    if scene.angle >= 55 and not scene.attached:
        scene.attached = True
        scene.origin_z = scene.planner.tcp(scene.raw)[2]
    if scene.angle < 55:
        scene.attached = False
    read = scene.read()
    snap = read.snapshot
    base = snap["fixed_wrist"]["camera1"]
    frame_key = scene.ref["frame_id"]
    if getattr(plugin, "job", None) is None:
        stamp0 = bound_frames.setdefault(frame_key, base["captured_ns"])
        base["captured_ns"] = stamp0
        base["identity"] = {k: v for k, v in scene.ref.items() if k != "object_id"}
    if onboard:
        snap["fixed_wrist"].pop("camera2", None)
        base["exposure_pwm_deg"] = scene.angle
    if (onboard or scene.p["vision_mode"] == "gemini_only") and angle != angle:
        base.update(exposure_pwm_deg=None, exposure_pwm_unwritten=True)
    ref = dict(base["identity"], object_id="task-0")
    base["target_ref"] = ref
    for cam in snap["fixed_wrist"].values():
        cam["driver"] = state["gripper"]["session_id"]
    for cam in snap["fixed_wrist"].values():
        cam["planner_socket"] = plan_socket
        station.remember(cam)
    src = snap["sources"] = {}
    times = {}
    for j, row in state.items():
        port = "joint_" + j.removeprefix("arm_")
        fresh = (
            stamp - int(max(0, row["receipt_age_ms"]) * 1e6)
            if row["feedback_valid"]
            else stamp
        )
        snap["joints"][j].update(
            session_id=row["session_id"],
            backend="fake",
            phase=row["phase"],
            feedback_valid=row["feedback_valid"],
            source_feedback_valid=row["feedback_valid"],
            estimated_receipt_monotonic_ns=fresh,
            abi_status="fields_valid",
        )
        if j == "gripper":
            snap["joints"][j]["last_written_deg"] = {"value": angle if angle == angle else None}
        src[port] = dict(sensor_origin="real", source_epoch="fixture", status="ok")
        times[port] = stamp
    snap["cameras"] = {
        "camera1": dict(
            source_epoch="base",
            objects=[
                dict(
                    target_ref=ref,
                    label="方块",
                    camera_position_m=dict(x_m=0.0, y_m=0.0, z_m=0.25, valid=True),
                )
            ],
        )
    }
    if onboard:
        obj = snap["cameras"]["camera1"]["objects"][0]
        obj.update(number=1, role="target", class_name="unknown", color="purple",
                   center_m=[.2, 0, .042], projected_width_m=.068)
        base["objects"] = [obj]
        base.pop("planner_socket", None)
    for port in ("camera", "camera2", "yolo_json", "yolo2_json"):
        if "2" in port and "camera2" not in snap["fixed_wrist"]:
            continue
        src[port] = dict(
            sensor_origin="real",
            source_epoch="base" if "2" not in port else "wrist",
            status="ok",
        )
        times[port] = snap["fixed_wrist"]["camera2" if "2" in port else "camera1"][
            "captured_ns"
        ]
    snap["conditions"] = {
        k: {"value": True, "source": "yolo_json"}
        for k in (
            "same_target_aligned",
            "validated_lift_path",
            "held_object_evidence",
            "validated_release_path",
        )
    }
    return dict(
        snapshot=snap,
        session="fixture",
        generation=7,
        images={},
        received_monotonic_ns=times,
    )


def wait(fn, deadline=15):
    end = time.monotonic() + deadline
    while time.monotonic() < end:
        value = fn()
        if value:
            return value
        time.sleep(0.025)
    raise RuntimeError("timed_out_waiting_for_fixture")


station = StationPlans(scene.p)
plan_service = serve(station)
plan_socket = plan_service.__enter__()
try:
    server.local_plugins.set_enabled("jetmax_basic_actions", True)
    server.controller.change_mode("decision")
    server.controller.start()
    server.decision_service.set_mode("execute")
    sid = server.decision_service.goals.ex_session
    server.jetmax.scope_for = lambda _: TrustedControlContext(
        "fixture", ("local",), sid
    )
    runtime = server.jetmax.runtime
    runtime.observations.source = observation
    assert runtime.observations.decision_frames is server.decision_service.observations
    plugin = server.local_plugins.records["jetmax_basic_actions"].plugin
    wait(lambda: plugin.jetmax_port_facts(configs["grasp"]["aid"])["server_visible"])

    def call(method, rid, **kw):
        reply = server.jetmax.handle(
            "loopback",
            "jetmax." + method,
            dict(
                schema_version=2,
                request_id=rid,
                caller_ref="tester",
                ex_session=sid,
                **kw,
            ),
            None,
        )[0]
        if not reply["ok"]:
            raise RuntimeError(reply)
        return reply["data"]

    # Only this local-only FakeBackend fixture supplies synthetic axis health.
    # Exercise each real permission transition and assert the cold-start preopen.
    from astrbot_ex.jetmax_permissions import JOINTS
    from unittest.mock import patch
    perms = server.joint_permissions
    with patch.object(perms, "snapshot", return_value={"joints": {j: {} for j in JOINTS}}):
        for joint in JOINTS:
            perms.change(server, dict(joint=joint, revision=perms.revision, allowed=True))
    class OfflineModel(StructuredBackend):
        structured_only = False

        def request_step_json(self, messages, schema, **kwargs):
            kwargs["check_frame"]()
            ask = json.loads(messages[1]["content"][0]["text"])
            if ask["instruction"] == "放回原处":
                return {"action": "place", "number": 0}
            assert ask["objects"][0]["color"] == "purple"
            return {"action": "grasp", "number": 1}

    model = OfflineModel() if onboard else StructuredBackend()
    server.decision_service.backend = model
    completed = {}
    for name, action in configs.items():
        scene.ref = dict(scene.ref, frame_id=name + "-first")
        cat = call("catalog.get", "cat")
        readiness = next(
            a["readiness"] for a in cat["actions"] if a["action_id"] == action["aid"]
        )
        assert readiness["permitted"], readiness
        text = {
            "approach": "接近基座相机的方块",
            "grasp": "抓取基座相机的方块",
            "place": "放回 block-start",
        }[name]
        if onboard:
            text = "把蓝色杯子抓起来" if name == "grasp" else "放回原处"
        kw = dict(
            steps=[dict(text=text)],
            catalog_version=cat["catalog_version"],
            prompt_version=cat["prompt_version"],
        )
        submit = call("execution.submit", name, **kw)
        exe = submit["execution_ref"]

        def terminal():
            info = call("execution.get", "get", execution_ref=exe)
            if info.get("terminal_event_id") or info["state"] not in (
                "binding",
                "admitting",
                "submitted",
            ):
                return info

        info = wait(terminal, 65 if onboard else 25)
        assert call("execution.submit", name, **kw)["execution_ref"] == exe
        assert info.get("terminal_event_id"), info
        completed[name] = (kw, exe, info["terminal_event_id"])
        (root / (name + ".json")).write_text(json.dumps(info, indent=2))
        print(
            name,
            info["state"],
            info.get("reason"),
            info["physical"].get("status"),
            info["physical"].get("details", {}).get("cause"),
            flush=True,
        )
        assert info.get("physical", {}).get("status") == "succeeded", name
    events = driver_read("events")
    (root / "driver-writes.json").write_text(json.dumps(events))
    assert any(e[0] == "pwm" for e in events)
    if onboard or scene.p["vision_mode"] == "gemini_only":
        assert next(e for e in events if e[0] == "pwm")[2] == scene.p["release_deg"]
    # Reopen the same durable data directory with a new EX runtime. Read the
    # prior receipts and verify the fake hardware log before enabling any plugin.
    server.server_close()
    server = build_server("127.0.0.1", 0, 40)
    sid = server.decision_service.goals.ex_session
    server.jetmax.scope_for = lambda _: TrustedControlContext(
        "fixture", ("local",), sid
    )
    recovered = {}
    for name, (kw, exe, event) in completed.items():
        row = call("execution.get", "restart-" + name, execution_ref=exe)
        assert row["terminal_event_id"] == event
        assert row["physical"]["status"] == "succeeded"
        recovered[name] = dict(execution_ref=exe, terminal_event_id=event)
    assert driver_read("events") == events
    (root / "recovery.json").write_text(
        json.dumps(dict(recovered=recovered, additional_writes=0), indent=2)
    )
finally:
    try:
        server.server_close()
    finally:
        plan_service.__exit__(None, None, None)
        fixture_link.send("stop")
    driver.join(5)
    if driver.is_alive():
        driver.terminate()
        driver.join()
