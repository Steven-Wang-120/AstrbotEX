"""Compute measured observations from Nano frames. Partial results are diagnostic."""

import base64

import cv2
import numpy as np

from .measure import (
    decode_mask,
    locate,
    matrix,
    rays,
    single,
    surface,
    wrist_geometry,
    yaw_transform,
)
from . import digest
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
        planner = Planner(p)
        raw = frame["raw"]
        tcp = planner.checked(raw)
        yaw = (raw[0] - planner.zero[0]) / planner.scale[0]
        row = single(detection["objects"], {"cube", "sim_block"})
        obs["target_ref"] = row["target_ref"]
        intr = frame["intrinsics"]
        if frame["identity"]["camera_id"] == "camera2":
            if frame["device"] != p["wrist_device"] or intr != p["wrist_intrinsics"]:
                raise ValueError("wrist_calibration_mismatch")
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
            t = yaw_transform(yaw) @ matrix(p["T_turntable_rgb"])
            obs["surface_m"] = surface(detection, depth, intr, t).tolist()
            try:
                obs.update(locate(detection, depth, intr, t, p))
                obs["above_support"] = bool(
                    np.dot(obs["center_m"], p["table_plane"][:3])
                    + p["table_plane"][3]
                    - p["block_size_m"][2] / 2
                    >= p["prelift_m"] - p["surface_error_m"]
                )
                obs["center_camera_m"] = (
                    t[:3, :3].T @ (np.asarray(obs["center_m"]) - t[:3, 3])
                ).tolist()
                near = np.r_[
                    obs["center_m"][:2], obs["center_m"][2] + p["preview_clearance_m"]
                ]
                obs["preview_path"] = planner.route(raw, near)
                obs["pregrasp_m"] = near.tolist()
                current = planner.tcp(raw)
                obs["lift_path_checked"] = bool(
                    planner.route(raw, current + [0, 0, p["lift_m"]])
                )
                obs["release_path_checked"] = bool(
                    planner.route(raw, np.r_[current[:2], p["return_tcp_z_m"]])
                )
            except ValueError as exc:
                obs["reasons"].append(str(exc))
            axis = yaw_transform(yaw)[:3, :3] @ np.asarray(p["pad_axis_tcp"])
            projection = []
            for pad in ("gripper_left", "gripper_right"):
                mask = decode_mask(single(detection["objects"], {pad}), depth.shape)
                v, u = np.nonzero(mask & (depth >= 0.04) & (depth <= 1.0))
                if len(u) < max(12, 0.25 * mask.sum()):
                    raise ValueError("pad_depth_insufficient")
                pts = rays(np.column_stack((u, v)), intr) * depth[v, u, None]
                projection.append((pts @ t[:3, :3].T + t[:3, 3]) @ axis)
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
        cv2.putText(out, obj["class_name"], (x, max(y, 20)), 0, 0.55, color, 1)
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
