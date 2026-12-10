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


def depth_points(row, depth, intr, transform, profile):
    if depth.shape != (intr["height"], intr["width"]):
        raise ValueError("unpaired_depth")
    mask = decode_mask(row, depth.shape)
    radius = profile.get("mask_erode_px", 2)
    kernel = np.ones((2 * radius + 1, 2 * radius + 1), np.uint8)
    inside = cv2.erode(mask.astype(np.uint8), kernel, borderType=cv2.BORDER_CONSTANT,
                       borderValue=0).astype(bool)
    v, u = np.nonzero(inside & np.isfinite(depth) & (depth >= 0.04) & (depth <= 1.0))
    minimum = max(12, 0.25 * inside.sum())
    if len(u) < minimum:
        raise ValueError("depth_support_insufficient")
    z = depth[v, u] - profile.get("depth_bias_m", 0.0)
    median = np.median(z)
    mad = np.median(np.abs(z - median))
    band = max(3 * 1.4826 * mad, profile.get("surface_error_m") or 0.003)
    keep = (z > 0) & (np.abs(z - median) <= band)
    if keep.sum() < minimum:
        raise ValueError("depth_support_insufficient")
    uv = np.column_stack((u[keep], v[keep]))
    optical = rays(uv, intr) * z[keep, None]
    t = matrix(transform)
    return optical @ t[:3, :3].T + t[:3, 3], uv


def footprint(xy, shape):
    if shape == "cylinder":
        origin = np.mean(xy, axis=0)
        x, y = (xy - origin).T
        fit, _, rank, _ = np.linalg.lstsq(
            np.column_stack((2*x, 2*y, np.ones(len(x)))), x*x + y*y, rcond=None)
        center = origin + fit[:2]
        diameter = 2 * np.median(np.linalg.norm(xy - center, axis=1))
        if rank < 3 or not 0.003 <= diameter <= 0.40:
            raise ValueError("degenerate_footprint")
        return center, np.array([diameter, diameter]), 0.0
    box = cv2.boxPoints(cv2.minAreaRect(np.asarray(xy, np.float32)))
    edges = np.roll(box, -1, axis=0) - box
    axis = edges[np.argmax(np.linalg.norm(edges, axis=1))]
    if np.linalg.norm(axis) < 0.003:
        raise ValueError("degenerate_footprint")
    axis = axis / np.linalg.norm(axis)
    basis = np.column_stack((axis, [-axis[1], axis[0]]))
    lo, hi = np.quantile(xy @ basis, [0.01, 0.99], axis=0)
    if np.min(hi - lo) < 0.003:
        raise ValueError("degenerate_footprint")
    sides = hi - lo
    yaw = np.arctan2(axis[1], axis[0])
    if sides[1] > sides[0]:
        sides = sides[::-1]
        yaw += np.pi / 2
    return basis @ ((lo + hi) / 2), sides, float(yaw)


def locate(seg, depth_m, intrinsics, transform, profile):
    if depth_m.shape != (seg["height"], seg["width"]):
        raise ValueError("unpaired_depth")
    obj = single(seg["objects"], {"sim_block", "cube"})
    xyz, uv = depth_points(obj, depth_m, intrinsics, transform, profile)
    plane = np.asarray(profile["table_plane"], float)
    n = plane[:3]
    if plane.shape != (4,) or not np.isclose(np.linalg.norm(n), 1) or n[2] <= 0:
        raise ValueError("invalid_table_plane")
    heights = xyz @ n + plane[3]
    foreground = xyz[heights > profile["surface_error_m"]]
    if len(foreground) < 12:
        raise ValueError("foreground_insufficient")
    top_h = np.quantile(foreground @ n, 0.90)
    band = max(0.005, 1.5 * profile["surface_error_m"])
    cap = foreground[np.abs(foreground @ n - top_h) <= band]
    transform = matrix(transform)
    along = np.cross([0, 1, 0], n)
    along /= np.linalg.norm(along)
    basis = np.column_stack((along, np.cross(n, along)))
    size = np.asarray(profile["block_size_m"], float)
    shape = profile.get("target_shape", "box")
    for points, method in ((cap, "top"), (foreground, "foreground")):
        if len(points) < 12:
            continue
        try:
            center_xy, sides, yaw = footprint(points @ basis, shape)
        except ValueError:
            continue
        # A sliver on a known block does not establish its lateral centre.
        if np.min(sides) < 0.5 * min(size[:2]):
            continue
        center = basis @ center_xy + n * (top_h - size[2] / 2)
        break
    else:
        if abs(top_h + plane[3] - size[2]) > 2 * profile["surface_error_m"]:
            raise ValueError("top_footprint_incomplete")
        direction = rays(uv.mean(axis=0)[None, :], intrinsics)[0] @ transform[:3,:3].T
        den = direction @ n
        distance = (size[2]/2 - plane[3] - transform[:3,3] @ n) / den if abs(den)>1e-6 else -1
        if distance <= 0:
            raise ValueError("target_ray_outside_workspace")
        center = transform[:3,3] + distance * direction
        # Unknown yaw: use the diagonal as a conservative upper bound for a box.
        sides, yaw, method = size[:2], None, "ray_plane"
    return dict(target_ref=obj["target_ref"], center_m=center.tolist(), support=len(foreground),
                shape=shape, sides_m=sides.tolist(), yaw_rad=yaw, localization_method=method)


def projected_width(location, heading, dimensions):
    sides = np.maximum(np.sort(location["sides_m"])[::-1], sorted(dimensions[:2], reverse=True))
    if location["shape"] == "cylinder":
        return float(max(sides))
    if location["yaw_rad"] is None:
        return float(np.linalg.norm(sides))
    angle = location["yaw_rad"] - heading
    return float(abs(np.sin(angle))*sides[0] + abs(np.cos(angle))*sides[1])


def surface(seg, depth_m, intrinsics, transform, profile=None):
    row = single(seg["objects"], {"sim_block", "cube"})
    xyz, _ = depth_points(row, depth_m, intrinsics, transform, profile or {})
    return np.median(xyz, axis=0)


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
