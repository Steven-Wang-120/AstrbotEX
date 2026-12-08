"""Sensor-only geometry in metres. T_parent_child maps child into parent."""

import base64
import math

import cv2
import numpy as np


from .validation import matrix


def yaw_transform(angle, xyz=(0.0, 0.0, 0.0)):
    c, s = math.cos(angle), math.sin(angle)
    return np.array(
        [[c, -s, 0, xyz[0]], [s, c, 0, xyz[1]], [0, 0, 1, xyz[2]], [0, 0, 0, 1.0]]
    )


def decode_mask(row, shape):
    raw = base64.b64decode(row["mask_png"], validate=True)
    mask = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_GRAYSCALE)
    if mask is None or mask.shape != shape:
        raise ValueError("unpaired_mask")
    return mask.astype(bool)


def rays(uv, k):
    intrinsic = np.array([[k["fx"], 0, k["cx"]], [0, k["fy"], k["cy"]], [0, 0, 1.0]])
    if k["model"] not in ("NONE", "BROWN_CONRADY", "BROWN_CONRADY_K6"):
        raise ValueError("unknown_lens_model")
    xy = cv2.undistortPoints(
        np.asarray(uv, dtype=float).reshape(-1, 1, 2),
        intrinsic,
        np.asarray(k["coeff"], dtype=float),
    ).reshape(-1, 2)
    return np.column_stack((xy, np.ones(len(xy))))


def single(objects, labels):
    matches = [x for x in objects if x["class_name"] in labels]
    if len(matches) != 1:
        raise ValueError("ambiguous_detections" if matches else "target_not_visible")
    return matches[0]


def locate(seg, depth_m, intrinsics, transform, profile):
    shape = (seg["height"], seg["width"])
    if depth_m.shape != shape or shape != (intrinsics["height"], intrinsics["width"]):
        raise ValueError("unpaired_depth")
    obj = single(seg["objects"], {"sim_block", "cube"})
    mask = decode_mask(obj, shape)
    inside = cv2.erode(mask.astype("uint8"), np.ones((3, 3), "uint8")).astype(bool)
    ok = inside & np.isfinite(depth_m) & (depth_m >= 0.04) & (depth_m <= 1.0)
    if ok.sum() < max(12, inside.sum() * 0.25):
        raise ValueError("depth_support_insufficient")
    v, u = np.nonzero(ok)
    optical = rays(np.column_stack((u, v)), intrinsics) * depth_m[v, u, None]
    t = matrix(transform)
    xyz = optical @ t[:3, :3].T + t[:3, 3]
    n = np.asarray(profile["table_plane"][:3], float)
    if not np.isclose(np.linalg.norm(n), 1) or n[2] <= 0:
        raise ValueError("invalid_table_plane")
    height = xyz @ n + profile["table_plane"][3]
    foreground = xyz[height > profile["surface_error_m"]]
    if len(foreground) < 12:
        raise ValueError("foreground_insufficient")
    top_h = float(np.quantile(foreground @ n, 0.90))
    top = foreground[np.abs(foreground @ n - top_h) <= profile["surface_error_m"]]
    if len(top) < 12:
        raise ValueError("top_support_insufficient")
    # An edge or a narrow front-face strip is insufficient to locate a block centre.
    along = np.cross([0, 1, 0], n)
    along /= np.linalg.norm(along)
    plane_xy = np.column_stack((top @ along, top @ np.cross(n, along)))
    rect = cv2.minAreaRect(np.asarray(plane_xy, np.float32))
    sides = sorted(rect[1])
    expected = sorted(profile["block_size_m"][:2])
    if any(
        abs(a - b) > 2 * profile["surface_error_m"] for a, b in zip(sides, expected)
    ):
        raise ValueError("top_footprint_incomplete")
    center = (
        along * rect[0][0]
        + np.cross(n, along) * rect[0][1]
        + n * (np.median(top @ n) - profile["block_size_m"][2] / 2)
    )
    return dict(
        target_ref=obj["target_ref"], center_m=center.tolist(), support=len(top)
    )


def surface(seg, depth_m, intrinsics, transform):
    """Visible-surface anchor for t0/t1, including partially occluded contours."""
    shape = (seg["height"], seg["width"])
    row = single(seg["objects"], {"sim_block", "cube"})
    m = decode_mask(row, shape)
    valid = m & np.isfinite(depth_m) & (depth_m >= 0.04) & (depth_m <= 1.0)
    if valid.sum() < max(12, m.sum() * 0.25):
        raise ValueError("anchor_depth_insufficient")
    v, u = np.nonzero(valid)
    p = rays(np.column_stack((u, v)), intrinsics) * depth_m[v, u, None]
    t = matrix(transform)
    return np.median(p @ t[:3, :3].T + t[:3, 3], axis=0)


def wrist_geometry(seg, px_mm):
    shape = (seg["height"], seg["width"])
    points = []
    for label in ("gripper_left", "gripper_right", "block"):
        row = single(
            seg["objects"], {"cube", "sim_block"} if label == "block" else {label}
        )
        v, u = np.nonzero(decode_mask(row, shape))
        if len(u) < 12:
            raise ValueError("wrist_support_insufficient")
        points.append(np.column_stack((u, v)))
    left, right, target = points
    axis = right.mean(axis=0) - left.mean(axis=0)
    if np.linalg.norm(axis) < 1:
        raise ValueError("pad_axis_degenerate")
    axis /= np.linalg.norm(axis)
    perp = np.array([-axis[1], axis[0]])
    edge_l, edge_r = np.quantile(left @ axis, 0.95), np.quantile(right @ axis, 0.05)
    px = float(edge_r - edge_l)
    curve = np.asarray(px_mm, float)
    if not curve[0, 0] <= px <= curve[-1, 0]:
        raise ValueError("gap_outside_gauge")
    mid = axis * ((edge_l + edge_r) / 2) + perp * (
        (np.median(left @ perp) + np.median(right @ perp)) / 2
    )
    return dict(
        gap_mm=float(np.interp(px, curve[:, 0], curve[:, 1])),
        midpoint_px=mid.tolist(),
        target_px=np.median(target, axis=0).tolist(),
        gap_px=px,
    )
