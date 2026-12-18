"""Execute measured fixed-wrist stages through the existing B03 owner only."""

import time

import numpy as np

from . import active_cameras, frame_age_ms
from .kinematics import JOINT_NAMES
from .planner import Planner, array
from .plan_link import checked_route
from . import digest


class FixedWrist:
    expected_backend = "real"

    def __init__(self, profile, initial, handoffs):
        self.profile = profile
        self.p = profile["fixed_wrist"]
        self.cameras = active_cameras(self.p)
        self.single_camera = len(self.cameras) == 1
        self.check_gap = not self.single_camera or self.p.get("require_closing_gap_check", False)
        self.max_age_ns = frame_age_ms(self.p) * 1_000_000
        self.initial = initial
        self.handoffs = handoffs
        self.events = []
        self.floor = 0
        self.pressure_end = None

    def sample(self, job, floor=0, *, preopen=False):
        while True:
            job.check()
            now = time.monotonic_ns()
            if self.pressure_end and now >= self.pressure_end:
                raise ValueError("pressure_deadline")
            read = job.read()
            now = time.monotonic_ns()
            if (read.session, read.generation) != (
                self.initial.session,
                self.initial.generation,
            ):
                raise ValueError("worldstate_generation_changed")
            rows = read.snapshot.get("fixed_wrist", {})
            if (floor and self.p.get("target_geometry") == "rgbd"
                    and any(k not in rows or rows[k]["captured_ns"] <= floor for k in self.cameras)):
                # A moving arm has no paired observation. Wait for a new settled
                # exposure under the existing parent deadline.
                job.canceled.wait(.01)
                continue
            if not all(k in rows for k in self.cameras):
                raise ValueError("dual_observation_missing")
            base, wrist = rows["camera1"], rows.get("camera2") if not self.single_camera else None
            frames = [rows[k] for k in self.cameras]
            for camera, row, epoch in zip(self.cameras, frames, self.epochs):
                if (
                    row["identity"]["source_epoch"] != epoch
                    or row["identity"]["camera_id"] != camera
                    or row["driver"] != self.driver
                ):
                    raise ValueError("source_epoch_changed")
                if not row["validated_exposure"] or row["profile_hash"] != self.hash:
                    raise ValueError("frame_profile_unverified")
                if not 0 <= now - row["captured_ns"] <= self.max_age_ns:
                    raise ValueError("stale_frame")
                if row.get("models") != self.p["model_hashes"]:
                    raise ValueError("model_version_changed")
            stamps = [row["captured_ns"] for row in frames]
            if min(stamps) <= floor:
                job.canceled.wait(0.005)
                continue
            if not self.single_camera and max(stamps) - min(stamps) > self.p["max_camera_skew_ms"] * 1e6:
                raise ValueError("dual_camera_skew")
            raw = []
            after_feedback = True
            for name, port in zip(
                (*JOINT_NAMES, "gripper"),
                ("joint_base", "joint_shoulder", "joint_elbow", "joint_gripper"),
            ):
                job.observations.check_source(read, port, max_age_ms=200)
                joint = read.snapshot["joints"][name]
                if (
                    joint["session_id"] != self.driver
                    or joint["phase"] != "idle"
                    or joint["backend"] != self.expected_backend
                ):
                    raise ValueError("driver_not_ready")
                if (
                    joint.get("motion_configured") is not True
                    or joint.get("control_enabled") is not True
                ):
                    raise ValueError("driver_control_unavailable")
                if name != "gripper":
                    after_feedback &= joint["estimated_receipt_monotonic_ns"] > floor
                    raw.append(joint["position_raw"]["value"])
            if not after_feedback:
                job.canceled.wait(0.005)
                continue
            self.last_pwm = (
                read.snapshot["joints"]["gripper"]
                .get("last_written_deg", {})
                .get("value")
            )
            startup = preopen and self.last_pwm is None and base.get("exposure_pwm_unwritten") is True
            if (self.single_camera or self.p.get("target_geometry") == "rgbd") and (
                    (self.last_pwm is None and not startup) or base.get("exposure_pwm_deg") != self.last_pwm):
                raise ValueError("capture_pwm_changed")
            if any(
                np.max(np.abs(array(r["raw"], (3,)) - raw)) > self.p["settle_raw"]
                for r in frames
            ):
                raise ValueError("capture_pose_changed")
            if self.p.get("target_geometry") == "rgbd":
                return base, wrist, raw
            if self.single_camera and self.target_key(base) != self.target:
                raise ValueError("target_moved_or_lost")
            point = array(base.get("surface_m"), (3,))
            if np.linalg.norm(point[:2] - self.anchor[:2]) > self.anchor_radius:
                raise ValueError("target_moved_or_lost")
            return base, wrist, raw

    def send(self, job, phase, port, goal, rows):
        job.check()
        now = time.monotonic_ns()
        if self.pressure_end and now >= self.pressure_end:
            raise ValueError("pressure_deadline")
        rows = tuple(r for r in rows if r is not None)
        stamps = [r["captured_ns"] for r in rows]
        if not 0 <= now - min(stamps) <= self.max_age_ns:
            raise ValueError("stale_frame")
        native = job.client(port).new_goal()
        for key, value in goal.items():
            setattr(native, key, float(value) if key == "target_deg" else value)
        job.observations.pin(port, rows)
        outcome = job.segment(port, native, monitor=self.guard)

        def field(obj, key):
            return obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)

        state = field(outcome, "final_state")
        ref = dict(
            outcome=field(outcome, "outcome"),
            final_state={
                key: field(state, key)
                for key in (
                    "write_started_ns",
                    "write_finished_ns",
                    "goal_id",
                    "session_id",
                    "command_written",
                    "position_raw",
                    "last_written_deg",
                )
            },
        )
        if port != "gripper_move":
            ref["final_state"].pop("last_written_deg")
        self.floor = time.monotonic_ns()
        self.events.append(
            dict(
                phase=phase,
                port=port,
                goal=goal,
                result=ref,
                captured_ns=stamps,
                submitted_ns=now,
                frames=[r["identity"] for r in rows],
            )
        )
        expected = "command_written" if port == "gripper_move" else "target_observed"
        final = ref["final_state"]
        if (
            not final["goal_id"]
            or final["goal_id"] != job.last_segment_goal_id
            or final["session_id"] != self.driver
        ):
            raise ValueError("segment_result_identity_changed")
        if (
            not (
                isinstance(final["write_started_ns"], int)
                and isinstance(final["write_finished_ns"], int)
                and 0 < final["write_started_ns"] <= final["write_finished_ns"]
            )
            or final["command_written"] is not True
        ):
            raise ValueError("write_evidence_missing")
        if ref.get("outcome") != expected:
            raise ValueError("driver_outcome_unconfirmed")
        if port == "gripper_move":
            final = ref.get("final_state", {})
            if (
                final.get("command_written") is not True
                or final.get("last_written_deg") != goal["target_deg"]
            ):
                raise ValueError("pwm_write_unconfirmed")
        return self.sample(job, self.floor)

    def guard(self):
        if self.pressure_end and time.monotonic_ns() >= self.pressure_end:
            raise ValueError("pressure_deadline")

    def move(self, job, phase, xyz):
        base, wrist, raw = self.sample(job, self.floor)
        trajectory = checked_route(self.planner, raw, xyz, base, wrist)
        for port, goal in trajectory:
            i = JOINT_NAMES.index(port.removesuffix("_move"))
            self.planner.check_segment(raw, i, goal["target_raw"])
            if phase == "descend" and not self.single_camera:
                self.aligned(wrist)
            base, wrist, raw = self.send(job, phase, port, goal, (base, wrist))
            i = JOINT_NAMES.index(port.removesuffix("_move"))
            if abs(raw[i] - goal["target_raw"]) > self.p["settle_raw"]:
                raise ValueError("joint_settle_unconfirmed")
        if np.linalg.norm(self.planner.tcp(raw) - xyz) > self.p["pad_overlap_margin_m"]:
            raise ValueError("tcp_settle_unconfirmed")
        return base, wrist, raw

    def aligned(self, wrist):
        if (
            np.linalg.norm(array(wrist.get("error_xy_m"), (2,)))
            > self.p["pad_overlap_margin_m"]
        ):
            raise ValueError("wrist_alignment_insufficient")

    def gap(self, base, wrist):
        a = base["base_gap_mm"]
        if self.single_camera:
            if a is None or not np.isfinite(a) or a < 0:
                raise ValueError("pad_gap_unconfirmed")
            return a
        b = wrist["wrist"]["gap_mm"]
        if (
            not np.isfinite([a, b]).all()
            or min(a, b) < 0
            or abs(a - b) > self.p["gap_error_mm"]
        ):
            raise ValueError("pad_gap_unconfirmed")
        return (a + b) / 2

    @staticmethod
    def target_key(base):
        ref = base.get("target_ref") or {}
        keys = ("camera_id", "source_epoch", "stream_id", "object_id")
        if not all(ref.get(k) for k in keys):
            raise ValueError("target_moved_or_lost")
        return tuple(ref[k] for k in keys)

    def execute_fixed_wrist(self, job, name, params):
        if self.p.get("mode") != "commissioned":
            raise ValueError("fixed_wrist_observe_only")
        self.planner = Planner(self.p)
        if self.p.get("target_geometry") == "rgbd":
            from .onboard import execute
            return execute(self, job, name, params)
        initial = self.initial.snapshot["fixed_wrist"]
        key = (tuple(job.access["scope"]), self.initial.session)
        ticket = self.handoffs.pop(key, None)
        self.driver = initial["camera1"]["driver"]
        self.hash = digest(self.p)
        self.epochs = [
            initial[k]["identity"]["source_epoch"] for k in self.cameras
        ]
        orig = initial["camera1"]
        self.target = self.target_key(orig) if self.single_camera else None
        if name not in ("approach", "grasp", "place"):
            raise ValueError("fixed_wrist_action_unavailable")
        if name != "place" and orig.get("target_ref") != params["target_ref"]:
            raise ValueError("bound_target_mismatch")
        self.anchor = array(orig.get("surface_m"), (3,))
        self.anchor_radius = 0.025
        if name != "approach":
            if (
                not ticket
                or ticket["stage"] != ("approach" if name == "grasp" else "grasp")
                or (self.single_camera and ticket.get("target") != self.target)
                or ticket["hash"] != self.hash
                or ticket["driver"] != self.driver
                or ticket["epochs"] != self.epochs
                or np.linalg.norm(self.anchor[:2] - ticket["surface"][:2]) > 0.025
            ):
                raise ValueError("missing_measured_handoff")
            self.pressure_end = ticket.get("pressure_end")
        preopen = self.single_camera and name == "approach" and self.p.get("auto_open_before_approach", True)
        base, wrist, raw = self.sample(job, preopen=preopen)
        if preopen and self.last_pwm != self.p["release_deg"]:
            base, wrist, raw = self.send(job, "preopen", "gripper_move",
                                         dict(target_deg=self.p["release_deg"]), (base,))
        if name == "approach":
            center = array(base.get("center_m"), (3,))
            width_mm = self.p["block_size_m"][1] * 1000
            if self.single_camera:
                width_mm = float(base["projected_width_m"]) * 1000
                if self.last_pwm != self.p["release_deg"]:
                    raise ValueError("opening_baseline_unconfirmed")
                available = self.planner.command_width(self.last_pwm)
                if not 0 < width_mm <= available - 2000 * self.p["pad_overlap_margin_m"]:
                    raise ValueError("object_wider_than_gripper")
            hover = center + [0, 0, params["clearance_m"]]
            base, wrist, raw = self.move(job, "pregrasp", hover)
            xy = center[:2]
            if self.single_camera:
                if np.linalg.norm(array(base.get("center_m"), (3,)) - center) > self.p["pad_overlap_margin_m"]:
                    raise ValueError("target_moved_or_lost")
            else:
                correction = array(wrist.get("error_xy_m"), (2,))
                if np.linalg.norm(correction) > self.p["max_wrist_correction_m"]:
                    raise ValueError("wrist_target_mismatch")
                xy = center[:2] + correction
                self.move(job, "align", np.r_[xy, hover[2]])
                self.aligned(self.sample(job)[1])
            base, wrist, raw = self.move(job, "descend", np.r_[xy, center[2]])
            if not self.single_camera:
                self.aligned(wrist)
            self.handoffs[key] = dict(
                vision_mode=self.p.get("vision_mode", "dual_camera"),
                stage=name,
                target=self.target,
                width_mm=width_mm,
                surface=array(base["surface_m"], (3,)),
                pose=self.planner.tcp(raw),
                hash=self.hash,
                driver=self.driver,
                epochs=self.epochs,
            )
            return dict(
                approach_pose_measured=True,
                segments=self.events,
                same_target_fresh=True,
            )
        if name == "place":
            if (
                params.get("destination_region_ref") != self.p["fixture_id"]
                or "destination_pose" in params
            ):
                raise ValueError("destination_not_surveyed")
            base, wrist, raw = self.move(job, "return_to_support", ticket["pose"])
            if (
                abs(base["surface_m"][2] - ticket["surface"][2])
                > self.p["surface_error_m"] + self.p["holdout_error_m"]
            ):
                raise ValueError("support_height_unconfirmed")
            angle = params["release_deg"]
            if angle != self.p["release_deg"]:
                raise ValueError("release_profile_mismatch")
            base, wrist, raw = self.send(
                job, "release", "gripper_move", dict(target_deg=angle), (base, wrist)
            )
            if self.check_gap and (
                self.gap(base, wrist)
                <= ticket["width_mm"] + self.p["gap_error_mm"]
            ):
                raise ValueError("release_unconfirmed")
            return dict(released=True, segments=self.events)
        if not self.single_camera:
            self.aligned(wrist)
        if (
            np.linalg.norm(self.planner.tcp(raw) - ticket["pose"])
            > self.p["pad_overlap_margin_m"]
        ):
            raise ValueError("approach_pose_changed")
        last = self.gap(base, wrist) if self.check_gap else self.planner.command_width(self.last_pwm)
        self.anchor = array(base["surface_m"], (3,))
        self.anchor_radius = 0.035
        self.pressure_end = time.monotonic_ns() + int(
            self.p["pressure_timeout_s"] * 1e9
        )
        minimum = ticket["width_mm"] - self.p["preload_mm"]
        cap = min(params["target_grip_deg"], self.p["driver_limits"]["gripper"][1],
                  self.p.get("max_pwm_close_deg", 83 if self.single_camera else 90))
        previous_angle = self.last_pwm
        if self.single_camera and previous_angle is None:
            raise ValueError("starting_pwm_unknown")
        if previous_angle is None:
            # The two measured hysteresis branches bound the starting angle.
            starts = []
            for curve_name in ("open_deg_mm", "close_deg_mm"):
                curve = np.asarray(self.p[curve_name])[::-1]
                if not curve[0, 1] <= last <= curve[-1, 1]:
                    raise ValueError("starting_gap_unmeasured")
                starts.append(np.interp(last, curve[:, 1], curve[:, 0]))
            previous_angle = max(starts)
        for _ in range(1 + int(90 / max(0.1, self.p["step_mm"])) + 20):
            width = max(minimum, last - self.p["step_mm"])
            angle = round(self.planner.close_angle(width))
            if angle == previous_angle:
                if width <= minimum:
                    gap_confirmed = not self.check_gap or abs(last - ticket["width_mm"]) <= self.p["gap_error_mm"]
                    if self.last_pwm == angle and angle <= cap and gap_confirmed:
                        break
                else:
                    angle += 1
            if angle > cap or angle <= previous_angle:
                raise ValueError("closure_limit_or_no_progress")
            previous_angle = angle
            base, wrist, raw = self.send(
                job, "close", "gripper_move", dict(target_deg=angle), (base, wrist)
            )
            if not self.check_gap:
                last = self.planner.command_width(angle)
                if width <= minimum:
                    break
                continue
            current = self.gap(base, wrist)
            if (
                current > last + self.p["gap_error_mm"]
                or current < minimum - self.p["gap_error_mm"]
            ):
                raise ValueError("grip_gap_outside_envelope")
            if (
                abs(current - ticket["width_mm"])
                <= self.p["gap_error_mm"]
                and width <= minimum
            ):
                break
            last = current
        else:
            raise ValueError("closure_incomplete")
        initial_surface = array(base["surface_m"], (3,))
        for phase, height in (
            ("prelift", self.p["prelift_m"]),
            ("lift", self.p["lift_m"]),
        ):
            base, wrist, raw = self.move(job, phase, ticket["pose"] + [0, 0, height])
            if self.check_gap:
                self.gap(base, wrist)
            if (
                abs(base["surface_m"][2] - initial_surface[2] - height)
                > self.p["holdout_error_m"] + self.p["surface_error_m"]
            ):
                raise ValueError("object_lift_unconfirmed")
        hold_start = base["captured_ns"]
        held_until = max(time.monotonic_ns(), hold_start) + int(self.p["hold_s"] * 1e9)
        while base["captured_ns"] < held_until:
            previous_stamp = base["captured_ns"]
            base, wrist, raw = self.sample(
                job, min(r["captured_ns"] for r in (base, wrist) if r is not None)
            )
            if base["captured_ns"] - previous_stamp > self.max_age_ns:
                raise ValueError("hold_observation_gap")
            if (
                abs(base["surface_m"][2] - initial_surface[2] - self.p["lift_m"])
                > self.p["max_slip_m"]
            ):
                raise ValueError("object_slipped")
            if self.check_gap:
                self.gap(base, wrist)
        self.handoffs[key] = dict(ticket, stage=name, pressure_end=self.pressure_end)
        return dict(
            same_target_held=True,
            object_lift_measured=True,
            segments=self.events,
            lift_m=base["surface_m"][2] - initial_surface[2],
            hold_s=self.p["hold_s"],
        )
