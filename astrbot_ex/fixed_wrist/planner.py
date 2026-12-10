"""Bounded single-axis trajectories in a measured, obstacle-free joint corridor."""

import itertools
import math
import re

import numpy as np

from .kinematics import ArmGeometry, ArmLimits, JetMaxKinematics, JOINT_NAMES
from . import active_cameras, frame_age_ms
from .validation import matrix, bounded, integer


def array(value, shape):
    a = np.asarray(value, dtype=float)
    if a.shape != shape or not np.isfinite(a).all():
        raise ValueError("invalid_measurement")
    return a


class Planner:
    def __init__(self, p):
        self.p = p
        if not p:
            raise ValueError("profile_incomplete")
        single_camera = len(active_cameras(p)) == 1
        optional = set()
        if single_camera:
            optional.update(("T_tcp_wrist", "wrist_intrinsics", "max_wrist_correction_m",
                             "max_camera_skew_ms", "wrist_device", "wrist_rgb_topic",
                             "wrist_header_frame", "gap_px_mm", "open_deg_mm"))
            if not p.get("require_closing_gap_check", False):
                optional.add("gap_error_mm")
        if (
            any(v is None for k, v in p.items() if k not in optional)
            or p.get("mode") not in ("observe", "commissioned")
        ):
            raise ValueError("profile_incomplete")
        frame_age_ms(p)
        bounded(p.get("depth_bias_m", 0), -0.02, 0.02, "depth_bias_m")
        integer(p.get("mask_erode_px", 2), 2, 64, "mask_erode_px")
        if p.get("target_shape", "box") not in ("box", "cylinder"):
            raise ValueError("invalid_target_shape")
        if type(p.get("require_closing_gap_check", True)) is not bool:
            raise ValueError("invalid_gap_policy")
        bounded(p.get("max_pwm_close_deg", 83 if single_camera else 90), 1, 83 if single_camera else 90)
        if p["capture_timing_verified"] is not True:
            raise ValueError("exposure_time_unverified")
        limits = p["driver_limits"]["gripper"]
        if not isinstance(limits, (list, tuple)) or len(limits) != 2:
            raise ValueError("pwm2_profile_mismatch")
        low = integer(limits[0], 0, 89, "gripper_min")
        high = integer(limits[1], low + 1, 90, "gripper_max")
        integer(p["release_deg"], low, high, "release_deg")
        bounded(p.get("max_pwm_close_deg", 83 if single_camera else 90), low, high, "max_pwm_close_deg")
        if type(p.get("auto_open_before_approach", True)) is not bool:
            raise ValueError("invalid_auto_open_policy")
        for key in ("profile_evidence_sha256", "driver_config_sha256"):
            if not re.fullmatch(r"[a-f0-9]{64}", p[key]):
                raise ValueError("invalid_profile_digest:" + key)
        if not np.isclose(np.linalg.norm(array(p["pad_axis_tcp"], (3,))), 1):
            raise ValueError("invalid_pad_axis")
        for key in ("block_size_m", "pad_size_m"):
            if np.min(array(p[key], (3,))) <= 0:
                raise ValueError("invalid_dimension:" + key)
        if (not single_camera and not 0 < p["max_camera_skew_ms"] <= 200) or not 0 <= p["release_deg"] <= 90:
            raise ValueError("invalid_camera_skew_or_pwm")
        for key in (
            "tool_below_tcp_m",
            "settle_raw",
            "max_slip_m",
            "gap_error_mm",
            "max_wrist_correction_m",
            "preview_clearance_m",
        ):
            if key in optional:
                continue
            if not math.isfinite(p[key]) or p[key] < 0:
                raise ValueError("invalid_profile:" + key)
        geometry = p["geometry"]
        if set(geometry) != set(ArmGeometry.__dataclass_fields__):
            raise ValueError("incomplete_arm_geometry")
        self.zero = array(p["raw_at_zero"], (3,))
        self.scale = array(p["raw_per_rad"], (3,))
        self.box = array(p["transit_raw_box"], (3, 2))
        self.workspace = array(p["tcp_box_m"], (3, 2))
        if (
            np.any(self.scale == 0)
            or np.any(np.diff(self.box) <= 0)
            or np.any(np.diff(self.workspace) <= 0)
        ):
            raise ValueError("invalid_calibrated_range")
        self.radii = array(p["link_radii_m"], (3,))
        if np.min(self.radii) <= 0 or not isinstance(p["keepout_boxes_m"], list):
            raise ValueError("invalid_link_envelope")
        self.obstacles = [array(box, (3, 2)) for box in p["keepout_boxes_m"]]
        if any(np.any(np.diff(box) <= 0) for box in self.obstacles):
            raise ValueError("invalid_surveyed_obstacle")
        self.limits = array([p["driver_limits"][k] for k in JOINT_NAMES], (3, 2))
        if np.any(self.box[:, 0] < self.limits[:, 0]) or np.any(
            self.box[:, 1] > self.limits[:, 1]
        ):
            raise ValueError("corridor_outside_driver_limits")
        rad = np.sort((self.box - self.zero[:, None]) / self.scale[:, None], axis=1)
        self.kin = JetMaxKinematics(
            ArmGeometry(**geometry), ArmLimits(tuple(rad[:, 0]), tuple(rad[:, 1]))
        )
        for k in ("T_turntable_rgb", "T_tcp_wrist"):
            if k not in optional:
                matrix(p[k])
        for k in (
            "surface_error_m",
            "clearance_margin_m",
            "pad_overlap_margin_m",
            "step_mm",
            "preload_mm",
            "prelift_m",
            "hold_s",
            "pressure_timeout_s",
            "duration_ms",
            "lift_m",
        ):
            if not math.isfinite(p[k]) or p[k] <= 0:
                raise ValueError("invalid_profile:" + k)
        if (
            not 0
            <= p["holdout_error_m"]
            < min(p["clearance_margin_m"], p["pad_overlap_margin_m"])
        ):
            raise ValueError("calibration_error_exceeds_clearance")
        if p["prelift_m"] >= p["lift_m"] or p["hold_s"] >= p["pressure_timeout_s"]:
            raise ValueError("invalid_lift_profile")
        n = array(p["table_plane"], (4,))
        if not np.isclose(np.linalg.norm(n[:3]), 1) or n[2] <= 0:
            raise ValueError("invalid_table_plane")
        for key in ("close_deg_mm", "open_deg_mm", "gap_px_mm"):
            if key in optional:
                continue
            c = np.asarray(p[key], float)
            if (
                c.ndim != 2
                or c.shape[1] != 2
                or len(c) < 2
                or not np.isfinite(c).all()
                or np.any(np.diff(c[:, 0]) <= 0)
            ):
                raise ValueError("invalid_gauge:" + key)
            if np.any(c < 0):
                raise ValueError("negative_gauge_measurement")
            if key == "gap_px_mm":
                if np.any(np.diff(c[:, 1]) <= 0):
                    raise ValueError("gap_not_monotone")
            elif np.any(np.diff(c[:, 1]) >= 0) or not low <= c[0, 0] < c[-1, 0] <= high:
                raise ValueError("command_gap_not_monotone")

    def tcp(self, raw):
        return np.asarray(self.kin.forward((array(raw, (3,)) - self.zero) / self.scale))

    def checked(self, raw):
        raw = array(raw, (3,))
        if np.any(raw < self.box[:, 0]) or np.any(raw > self.box[:, 1]):
            raise ValueError("pose_outside_surveyed_corridor")
        tcp = self.tcp(raw)
        self._check_tcp_bounds(tcp)
        if self.obstacles:
            yaw, shoulder, elbow = (np.asarray(raw) - self.zero) / self.scale
            g = self.kin.geometry
            radial = np.array([math.cos(yaw), math.sin(yaw), 0.0])
            pivot = radial * g.shoulder_radius + [0, 0, g.base_height]
            bend = (
                pivot
                + radial * g.upper_arm * math.sin(shoulder)
                + [0, 0, g.upper_arm * math.cos(shoulder)]
            )
            wrist = (
                bend
                + radial * g.forearm * math.cos(elbow)
                - [0, 0, g.forearm * math.sin(elbow)]
            )
            joints = (pivot, bend, wrist, tcp)
            # Inflate by the maximum displacement between consecutive checked raw ticks.
            delta = (
                g.upper_arm
                + g.forearm
                + g.shoulder_radius
                + g.tcp_radial
                + max(self.radii)
            ) / min(abs(self.scale))
            for j, radius in enumerate(self.radii):
                start, end = joints[j : j + 2]
                margin = radius + self.p["clearance_margin_m"] + delta
                for box in self.obstacles:
                    if self.intersects_box(
                        start, end, box[:, 0] - margin, box[:, 1] + margin
                    ):
                        raise ValueError("link_clearance")
        return tcp

    def _check_tcp_bounds(self, tcp):
        if np.any(tcp < self.workspace[:, 0]) or np.any(tcp > self.workspace[:, 1]):
            raise ValueError("tcp_outside_surveyed_workspace")
        plane = self.p["table_plane"]
        if (
            np.any(tcp @ plane[:3] + plane[3]
                   < self.p["tool_below_tcp_m"] + self.p["clearance_margin_m"])
        ):
            raise ValueError("table_clearance")

    def check_segment(self, start, joint, target):
        """Validate the same one-raw samples in both planning and the final write check."""
        start = array(start, (3,))
        end = start.copy()
        end[joint] = target
        if not np.isfinite(target) or np.any(np.minimum(start,end) < self.box[:,0]) or np.any(np.maximum(start,end) > self.box[:,1]):
            raise ValueError("pose_outside_surveyed_corridor")
        ticks = np.linspace(start[joint],target,max(2,math.ceil(abs(target-start[joint]))+1))
        poses = np.tile(start,(len(ticks),1))
        poses[:,joint] = ticks
        if self.obstacles:
            for pose in poses:
                self.checked(pose)
            return
        angles = (poses-self.zero)/self.scale
        if np.any(angles < self.kin.limits.lower) or np.any(angles > self.kin.limits.upper):
            raise ValueError("pose_outside_surveyed_corridor")
        xyz = self.kin.forward_components(*angles.T,sin=np.sin,cos=np.cos)
        self._check_tcp_bounds(np.column_stack(xyz))

    @staticmethod
    def intersects_box(start, end, lower, upper):
        enter, leave = 0.0, 1.0
        for p, d, lo, hi in zip(start, end - start, lower, upper):
            if abs(d) < 1e-12:
                if p < lo or p > hi:
                    return False
            else:
                a, b = sorted(((lo - p) / d, (hi - p) / d))
                enter = max(enter, a)
                leave = min(leave, b)
                if enter > leave:
                    return False
        return True

    def route(self, raw, xyz, *, include_stationary=False):
        start = array(raw, (3,))
        self.checked(start)
        goal = np.rint(
            self.zero
            + self.scale
            * np.asarray(self.kin.inverse(xyz, seed=(start - self.zero) / self.scale))
        ).astype(int)
        if np.linalg.norm(self.checked(goal) - xyz) > self.p["pad_overlap_margin_m"]:
            raise ValueError("quantized_pose_error")
        # Validate intermediate poses in the exact serial order of native ROS goals.
        for order in itertools.permutations(range(3)):
            current = start.copy()
            segments = []
            try:
                for joint in order:
                    delta = goal[joint] - current[joint]
                    if not delta and not include_stationary:
                        continue
                    self.check_segment(current, joint, goal[joint])
                    current[joint] = goal[joint]
                    segments.append(
                        (
                            JOINT_NAMES[joint] + "_move",
                            dict(
                                target_raw=int(goal[joint]),
                                duration_ms=self.p["duration_ms"],
                            ),
                        )
                    )
                return segments
            except ValueError:
                continue
        raise ValueError("no_clear_serial_path")

    def command_width(self, angle):
        curve = np.asarray(self.p["close_deg_mm"], float)
        if angle is None or not curve[0, 0] <= angle <= curve[-1, 0]:
            raise ValueError("starting_gap_unmeasured")
        return float(np.interp(angle, curve[:, 0], curve[:, 1]))

    def close_angle(self, width_mm):
        curve = np.asarray(self.p["close_deg_mm"], float)[::-1]
        if not curve[0, 1] <= width_mm <= curve[-1, 1]:
            raise ValueError("gap_outside_calibration")
        return float(np.interp(width_mm, curve[:, 1], curve[:, 0]))
