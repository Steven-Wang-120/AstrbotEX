"""Deterministic sensor fixture and fake controlled ROS port. No hardware connections."""

from pathlib import Path
from types import SimpleNamespace
import json
import time

import numpy as np
import pytest

from astrbot_ex.fixed_wrist.control import FixedWrist
from astrbot_ex.fixed_wrist.kinematics import JOINT_NAMES
from astrbot_ex.fixed_wrist.planner import Planner
from astrbot_ex.fixed_wrist.station import digest
from astrbot_ex.jetmax_language.owners import Job

ROOT = Path(__file__).resolve().parents[2]
BLOCK = (0.170, 0.002, 0.205)
RAW = [500, 500, 500]


def fixture_profile():
    p = json.loads((ROOT / "deploy/fixed_wrist/real.json").read_text())
    f = p["fixed_wrist"]
    f.update(
        mode="commissioned",
        fixture_id="block-start",
        wrist_device="fixture",
        gap_error_mm=2.0,
        preview_clearance_m=0.009,
        release_deg=45,
        return_tcp_z_m=BLOCK[2],
        pressure_timeout_s=45.0,
        hold_s=0.02,
        lift_m=0.04,
        prelift_m=0.015,
        profile_evidence_sha256="0" * 64,
        driver_config_sha256="0" * 64,
        base_header_frame="fixture",
        wrist_header_frame="fixture",
        capture_timing_verified=True,
        raw_at_zero=RAW.copy(),
        raw_per_rad=[400] * 3,
        geometry=dict(
            base_height=0.0844,
            shoulder_radius=0.00814,
            upper_arm=0.1284,
            forearm=0.138,
            tcp_radial=0.0168,
            tcp_down=0.0,
        ),
        settle_raw=5,
        transit_raw_box=[[370, 650], [380, 650], [380, 650]],
        driver_limits={k: [300, 700] for k in JOINT_NAMES} | {"gripper": [0, 90]},
        tcp_box_m=[[0.04, 0.30], [-0.12, 0.12], [0.18, 0.28]],
        tool_below_tcp_m=0.003,
        clearance_margin_m=0.0015,
        surface_error_m=0.001,
        pad_overlap_margin_m=0.0025,
        holdout_error_m=0.0008,
        max_slip_m=0.005,
        table_plane=[0.0, 0.0, 1.0, -0.19],
        block_size_m=[0.03] * 3,
        pad_size_m=[0.05, 0.004, 0.01],
        pad_axis_tcp=[0, 1, 0],
        keepout_boxes_m=[],
        link_radii_m=[0.003, 0.003, 0.003],
        gap_px_mm=[[0, 0], [100, 60]],
        close_deg_mm=[[0, 85], [85, 0]],
        open_deg_mm=[[0, 85], [85, 0]],
        step_mm=4.0,
        preload_mm=1.0,
        duration_ms=100,
        max_camera_skew_ms=100,
        max_wrist_correction_m=0.004,
        T_turntable_rgb=np.eye(4).tolist(),
        T_tcp_wrist=np.eye(4).tolist(),
        wrist_intrinsics=dict(
            width=320,
            height=240,
            fx=190,
            fy=190,
            cx=160,
            cy=120,
            model="NONE",
            coeff=[0] * 5,
        ),
    )
    p.update(
        vision_annotations_ready=True,
        camera_to_base={"kind": "turntable"},
        calibrated_workspace=True,
        lift_profiles={"block": [0.015, 0.04]},
        workspace_camera_id="camera1",
    )
    return p


@pytest.fixture(autouse=True)
def workstation(monkeypatch):
    from astrbot_ex.fixed_wrist.plan_link import StationPlans, serve

    plans = StationPlans(fixture_profile()["fixed_wrist"])
    with serve(plans) as path:
        monkeypatch.setattr(Scene, "station", plans, raising=False)
        monkeypatch.setattr(Scene, "socket_path", path, raising=False)
        yield


class Scene:
    def __init__(self):
        self.profile = fixture_profile()
        self.p = self.profile["fixed_wrist"]
        self.raw = RAW.copy()
        self.angle = 45.0
        self.attached = False
        self.origin_z = None
        self.planner = Planner(self.p)
        self.handoffs = {}
        self.sent = []
        self.fault = None
        self.sequence = 0
        self.canceled = False
        self.ref = dict(
            camera_id="camera1",
            stream_id="front",
            frame_id="first",
            source_epoch="base",
            object_id="task-0",
        )

    def read(self):
        now = time.monotonic_ns()
        self.sequence += 1
        tcp = self.planner.tcp(self.raw)
        z = BLOCK[2] + max(0.0, tcp[2] - self.origin_z) if self.attached else BLOCK[2]
        surface = [BLOCK[0], BLOCK[1], z + 0.014]
        gap = max(30.0, 85 - self.angle)
        rows = {}
        joint = {}
        stamps = {}
        for cam, epoch in (("camera1", "base"), ("camera2", "wrist")):
            row = dict(
                identity=dict(
                    camera_id=cam,
                    source_epoch=epoch,
                    stream_id="front" if cam == "camera1" else "wide",
                    frame_id=str(self.sequence),
                ),
                profile_hash=digest(self.p),
                driver="fixture",
                captured_ns=now,
                raw=self.raw.copy(),
                validated_exposure=True,
                models=self.p["model_hashes"],
            )
            row["planner_socket"] = getattr(self, "socket_path", None)
            if getattr(self, "station", None):
                self.station.remember(row)
            rows[cam] = row
        rows["camera1"].update(
            target_ref=self.ref, center_m=BLOCK, surface_m=surface, base_gap_mm=gap
        )
        rows["camera2"].update(wrist={"gap_mm": gap}, error_xy_m=[0.0, 0.0])
        if self.fault == "stale":
            rows["camera1"]["captured_ns"] -= 201_000_000
        if self.fault == "ambiguity":
            rows["camera1"].pop("surface_m")
        if self.fault == "restart":
            rows["camera2"]["identity"]["source_epoch"] = "new-session"
        for i, name in enumerate((*JOINT_NAMES, "gripper")):
            joint[name] = dict(
                session_id="fixture",
                phase="idle",
                backend="fake",
                control_enabled=True,
                motion_configured=True,
                estimated_receipt_monotonic_ns=now,
                position_raw={"value": self.raw[i % 3]},
            )
        return SimpleNamespace(
            snapshot={"fixed_wrist": rows, "joints": joint}, session="ex", generation=7
        )

    def pin(self, port, rows):
        assert all(time.monotonic_ns() - r["captured_ns"] < 200_000_000 for r in rows)

    def check_source(self, *a, **kw):
        pass

    def operate(self, port, request):
        assert request.deadline.monotonic_ns >= time.monotonic_ns()
        goal = vars(request.goal)
        self.sent.append((port, goal))
        if port == "gripper_move":
            self.angle = goal["target_deg"]
            if self.angle >= 55 and not self.attached:
                self.attached = True
                self.origin_z = self.planner.tcp(self.raw)[2]
            if self.angle < 55:
                self.attached = False
            result = dict(
                outcome="command_written",
                final_state={"command_written": True, "last_written_deg": self.angle},
            )
        else:
            self.raw[JOINT_NAMES.index(port.removesuffix("_move"))] = goal["target_raw"]
            result = dict(
                outcome="target_observed",
                final_state={"position_raw": goal["target_raw"]},
            )
        goal_id = "fixture-" + str(len(self.sent))
        stamp = time.monotonic_ns()
        result["final_state"].update(
            session_id="fixture",
            goal_id=goal_id,
            write_started_ns=stamp,
            write_finished_ns=stamp,
            command_written=True,
        )
        return SimpleNamespace(
            goal_id=goal_id,
            snapshot=lambda: dict(state="succeeded", durable_outcome="succeeded"),
            result=lambda: result,
            cancel=lambda: None,
        )

    def job(self, name):
        params = {"target_ref": self.ref}
        if name == "approach":
            params.update(clearance_m=0.01, approach_mode="visual_servo")
        if name == "grasp":
            params.update(target_grip_deg=65, lift_profile_ref="block")
        if name == "place":
            params = dict(destination_region_ref="block-start", release_deg=45)
        auth = SimpleNamespace(
            expires_monotonic_ns=time.monotonic_ns() + 60 * 10**9, session_id="ex"
        )
        initial = self.read()
        initial.snapshot["fixed_wrist"]["camera2"]["identity"]["source_epoch"] = "wrist"
        vision = FixedWrist(self.profile, initial, self.handoffs)
        vision.expected_backend = (
            "fake"  # Test-only transport; production requires real.
        )
        return Job(
            SimpleNamespace(
                actions=SimpleNamespace(request_parent_authorization=lambda *a: auth),
                ros=SimpleNamespace(
                    action_client=lambda port: SimpleNamespace(
                        new_goal=SimpleNamespace,
                        send_controlled_goal=lambda req: self.operate(port, req),
                    )
                ),
            ),
            dict(
                owner="jetmax_basic_actions",
                action_id="jetmax_basic_actions." + name + ".v1",
                command_id="parent-" + name,
                lease_ms=5000,
                params=params,
            ),
            dict(
                catalog=SimpleNamespace(profile=self.profile),
                observations=self,
                vision=vision,
                scope=["fixture"],
                check_handoff=lambda: None,
            ),
        )


def test_owner_approach_grasp_place():
    s = Scene()
    assert s.job("approach").execute()["approach_pose_measured"]
    assert s.job("grasp").execute()["object_lift_measured"]
    assert s.job("place").execute()["released"]
    assert 0.038 < s.p["lift_m"] < 0.042 and not s.attached
    assert all(
        0 <= g["target_deg"] <= 90 for port, g in s.sent if port == "gripper_move"
    )


@pytest.mark.parametrize(
    "fault",
    ["stale", "ambiguity", "restart", "pending", "cancel", "no_handoff", "wrong_ref"],
)
def test_zero_goals(fault):
    s = Scene()
    s.fault = fault
    j = s.job("grasp" if fault == "no_handoff" else "approach")
    if fault == "cancel":
        j.cancel()
    if fault == "pending":
        s.p["mode"] = "observe"
    if fault == "wrong_ref":
        j.command["params"]["target_ref"] = dict(s.ref, object_id="neighbor")
    with pytest.raises((ValueError, KeyError)):
        j.execute()
    assert s.sent == []
