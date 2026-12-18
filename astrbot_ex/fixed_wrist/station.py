"""Compute measured observations from Nano frames. Partial results are diagnostic."""

import base64

import cv2
import numpy as np

from .measure import (
    decode_mask,
    depth_points,
    projected_width,
    locate,
    matrix,
    rays,
    single,
    surface,
    wrist_geometry,
    yaw_transform,
)
from . import capture_cameras, digest
from .planner import Planner


def observe(frame, detection, profile):
    if (
        frame["identity"] != detection["identity"]
        or frame["sha256"] != detection["sha256"]
    ):
        raise ValueError("unpaired_result")
    p = profile["fixed_wrist"]
    obs = dict(
        identity=frame["identity"],
        sha256=frame["sha256"],
        profile_hash=digest(p),
        models=detection["models"],
        objects=[
            {k: v for k, v in obj.items() if k != "mask_png"}
            for obj in detection["objects"]
        ],
        reasons=[],
    )
    try:
        camera = frame["identity"]["camera_id"]
        if camera not in capture_cameras(p):
            raise ValueError("disabled_by_profile")
        planner = None
        if p.get("mode") == "commissioned" or (camera == "camera2" and p.get("target_geometry") != "rgbd"):
            planner = Planner(p)
        raw = frame.get("raw")
        yaw = None if raw is None else (raw[0] - p["raw_at_zero"][0]) / p["raw_per_rad"][0]
        dynamic = p.get("target_geometry") == "rgbd"
        if not dynamic:
            row = single(detection["objects"], {"cube", "sim_block"})
            obs["target_ref"] = row["target_ref"]
        intr = frame["intrinsics"]
        if frame["identity"]["camera_id"] == "camera2":
            if frame["device"] != p["wrist_device"] or intr != p["wrist_intrinsics"]:
                raise ValueError("wrist_calibration_mismatch")
            if dynamic:
                # The wrist is supplementary. Its pixels cannot replace Gemini depth.
                obs["auxiliary"] = True
                return obs
            tcp = planner.checked(raw)
            wrist = wrist_geometry(detection, p["gap_px_mm"])
            t = yaw_transform(yaw, tcp) @ matrix(p["T_tcp_wrist"])
            # Measure the projected lateral error on the surveyed block top plane.
            n = np.asarray(p["table_plane"][:3])
            directions = (
                rays([wrist["midpoint_px"], wrist["target_px"]], intr) @ t[:3, :3].T
            )
            parallel = directions @ n
            if np.min(np.abs(parallel)) < 1e-5:
                raise ValueError("wrist_projection_degenerate")
            distance = (
                p["block_size_m"][2] - p["table_plane"][3] - t[:3, 3] @ n
            ) / parallel
            if min(distance) <= 0:
                raise ValueError("wrist_projection_behind_camera")
            points = t[:3, 3] + directions * distance[:, None]
            obs.update(
                wrist=wrist,
                error_xy_m=(points[1] - points[0])[:2].tolist(),
                aligned=bool(
                    np.linalg.norm((points[1] - points[0])[:2])
                    <= p["pad_overlap_margin_m"]
                ),
                held_gap=bool(
                    abs(wrist["gap_mm"] - p["block_size_m"][1] * 1000)
                    <= p["gap_error_mm"]
                ),
            )
        else:
            if frame["device"] != p["camera_serial"]:
                raise ValueError("base_camera_mismatch")
            if frame.get("depth_key") != frame["identity"] or not frame.get(
                "depth_png_mm"
            ):
                raise ValueError("unpaired_depth")
            pixels = cv2.imdecode(
                np.frombuffer(
                    base64.b64decode(frame["depth_png_mm"], validate=True),
                    dtype=np.uint8,
                ),
                cv2.IMREAD_UNCHANGED,
            )
            if (
                pixels is None
                or pixels.dtype != np.uint16
                or pixels.shape != (intr["height"], intr["width"])
            ):
                raise ValueError("invalid_depth_encoding")
            depth = pixels.astype(float) * 0.001
            if yaw is None and dynamic:
                raise ValueError("exposure_joint_feedback_unavailable")
            if yaw is None:
                obs["surface_camera_m"] = surface(detection, depth, intr, np.eye(4), p).tolist()
                raise ValueError("exposure_joint_feedback_unavailable")
            t = yaw_transform(yaw) @ matrix(p["T_turntable_rgb"])
            if dynamic:
                from .scene import measure_scene
                obs["rgb_size"] = [intr["width"], intr["height"]]
                obs["objects"] = measure_scene(frame, detection, depth, t, p)
                obs["base_gap_mm"] = None
                return obs
            obs["surface_m"] = surface(detection, depth, intr, t, p).tolist()
            try:
                geometry_profile = p
                if p["mode"] == "observe" and p.get("surface_error_m") is None:
                    geometry_profile = dict(p, surface_error_m=p["observe_surface_error_m"])
                obs.update(locate(detection, depth, intr, t, geometry_profile))
                # A fixed wrist rotates with the final base heading. Resolve the
                # surveyed pad-to-pad direction in that pose.
                pad_axis = p.get("pad_axis_tcp")
                if pad_axis is not None:
                    if np.linalg.norm(pad_axis[:2]) < 0.1:
                        raise ValueError("invalid_horizontal_pad_axis")
                    heading = (np.arctan2(obs["center_m"][1], obs["center_m"][0])
                               + np.arctan2(pad_axis[1], pad_axis[0]) - np.pi / 2)
                    obs["projected_width_m"] = projected_width(obs, heading, p["block_size_m"])
                obs["above_support"] = bool(p.get("prelift_m") and
                    np.dot(obs["center_m"], p["table_plane"][:3])
                    + p["table_plane"][3]
                    - p["block_size_m"][2] / 2
                    >= p["prelift_m"] - p["surface_error_m"]
                )
                obs["center_camera_m"] = (
                    t[:3, :3].T @ (np.asarray(obs["center_m"]) - t[:3, 3])
                ).tolist()
                if planner is None:
                    return obs
                current = planner.checked(raw)
                obs["alignment_checked"] = bool(np.linalg.norm(
                    current[:2] - np.asarray(obs["center_m"])[:2]) <= p["pad_overlap_margin_m"])
                near = np.r_[
                    obs["center_m"][:2], obs["center_m"][2] + p["preview_clearance_m"]
                ]
                try:
                    obs["preview_path"] = planner.route(raw, near)
                except ValueError as exc:
                    obs["reasons"].append("preview:" + str(exc))
                obs["pregrasp_m"] = near.tolist()
                current = planner.tcp(raw)
                for field, destination in (
                    ("lift_path_checked", current + [0, 0, p["lift_m"]]),
                    ("release_path_checked", np.r_[current[:2], p["return_tcp_z_m"]]),
                ):
                    try:
                        planner.route(raw, destination)
                        obs[field] = True
                    except ValueError as exc:
                        obs["reasons"].append(field + ":" + str(exc))
            except ValueError as exc:
                obs["reasons"].append(str(exc))
            obs["base_gap_mm"] = None
            axis = yaw_transform(yaw)[:3, :3] @ np.asarray(p["pad_axis_tcp"])
            projection = []
            for pad in ("gripper_left", "gripper_right"):
                points, _ = depth_points(single(detection["objects"], {pad}), depth, intr, t, p)
                projection.append(points @ axis)
            a, b = sorted(projection, key=np.median)
            obs["base_gap_mm"] = float(
                (np.quantile(b, 0.05) - np.quantile(a, 0.95)) * 1000
            )
    except (KeyError, TypeError, ValueError, cv2.error) as exc:
        obs["reasons"].append(str(exc))
    return obs


def overlay(image, detection, observation, frame=None, profile=None):
    out = image.copy()
    for obj in detection["objects"]:
        mask = decode_mask(obj, out.shape[:2])
        color = {"gripper_left": (255, 220, 0), "gripper_right": (255, 0, 220)}.get(
            obj["class_name"], (0, 205, 255)
        )
        contours, _ = cv2.findContours(
            mask.astype(np.uint8), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE
        )
        cv2.drawContours(out, contours, -1, color, 2)
        x, y, *_ = obj["bbox_xyxy"]
        cv2.putText(out, str(obj.get("number", "")) + " " + obj["class_name"], (x, max(y, 20)), 0, 0.55, color, 1)
    if "pregrasp_m" in observation and frame is not None:
        p = profile["fixed_wrist"]
        yaw = (frame["raw"][0] - p["raw_at_zero"][0]) / p["raw_per_rad"][0]
        t = np.linalg.inv(yaw_transform(yaw) @ matrix(p["T_turntable_rgb"]))
        point = t[:3, :3] @ np.array(observation["pregrasp_m"]) + t[:3, 3]
        k = frame["intrinsics"]
        K = np.array([[k["fx"], 0, k["cx"]], [0, k["fy"], k["cy"]], [0, 0, 1.0]])
        uv, _ = cv2.projectPoints(
            point.reshape(1, 3), np.zeros(3), np.zeros(3), K, np.asarray(k["coeff"])
        )
        if point[2] > 0:
            cv2.drawMarker(
                out, tuple(uv.ravel().astype(int)), (0, 255, 0), cv2.MARKER_CROSS, 16, 2
            )
    reason = ", ".join(observation["reasons"])
    if reason:
        cv2.putText(out, reason[:75], (4, out.shape[0] - 8), 0, 0.42, (10, 155, 255), 1)
    return out
