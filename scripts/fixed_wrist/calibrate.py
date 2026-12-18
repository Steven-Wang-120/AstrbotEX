"""Fit turntable RGB and wrist optics to surveyed points; evaluate withheld poses."""

import argparse
import hashlib
import json
from pathlib import Path

import cv2
import numpy as np

from astrbot_ex.fixed_wrist.measure import yaw_transform


def rigid(source, dest):
    source, dest = map(lambda x: np.asarray(x, float), (source, dest))
    if (
        len(source) < 4
        or source.shape != dest.shape
        or np.linalg.matrix_rank(source - source.mean(0)) < 2
    ):
        raise ValueError("insufficient_spatial_spread")
    u, _, vt = np.linalg.svd((source - source.mean(0)).T @ (dest - dest.mean(0)))
    sign = np.linalg.det(vt.T @ u.T)
    r = vt.T @ np.diag([1, 1, sign]) @ u.T
    t = dest.mean(0) - r @ source.mean(0)
    result = np.eye(4)
    result[:3, :3], result[:3, 3] = r, t
    return result


def points(view):
    arr = np.asarray(view["surveyed_base_mm"], float) / 1000
    parent = yaw_transform(
        np.deg2rad(view["turntable_deg"]),
        np.asarray(view.get("tcp_base_mm", [0, 0, 0])) / 1000,
    )
    return (arr - parent[:3, 3]) @ parent[:3, :3]


def split(views):
    train = [x for x in views if x["split"] == "fit"]
    test = [x for x in views if x["split"] == "holdout"]
    if (
        not train
        or not test
        or set(x["pose_id"] for x in train) & set(x["pose_id"] for x in test)
    ):
        raise ValueError("independent_holdout_required")
    return train, test


def fit(ledger):
    train, test = split(ledger["gemini_views"])
    if len(set(x["turntable_deg"] for x in train)) < 2:
        raise ValueError("multiple_turntable_angles_required")
    src = np.concatenate([np.asarray(x["camera_xyz_mm"]) / 1000 for x in train])
    dst = np.concatenate([points(x) for x in train])
    base = rigid(src, dst)
    errors = np.concatenate(
        [
            np.linalg.norm(
                np.asarray(x["camera_xyz_mm"]) @ base[:3, :3].T / 1000
                + base[:3, 3]
                - points(x),
                axis=1,
            )
            for x in test
        ]
    )
    train, test = split(ledger["wrist_views"])
    size = tuple(ledger["wrist_image_size"])
    if len(train) < 3 or any(len(x["pixels"]) < 6 for x in train + test):
        raise ValueError("more_wrist_views_or_corners_required")
    fx = size[0] / 2
    seed = np.array([[fx, 0.0, size[0] / 2], [0.0, fx, size[1] / 2], [0.0, 0.0, 1.0]])
    objects = [points(x).astype("float32") for x in train]
    pixels = [np.asarray(x["pixels"], "float32") for x in train]
    _, K, D, _, _ = cv2.calibrateCamera(
        objects, pixels, size, seed, None, flags=cv2.CALIB_USE_INTRINSIC_GUESS
    )
    obj = np.concatenate(objects)
    im = np.concatenate(pixels)
    if np.linalg.matrix_rank(obj - obj.mean(0)) != 3:
        raise ValueError("wrist_corner_depth_spread_required")
    ok, r, t = cv2.solvePnP(obj, im, K, D)
    if not ok:
        raise ValueError("wrist_pose_fit_failed")
    camera = np.eye(4)
    camera[:3, :3], camera[:3, 3] = cv2.Rodrigues(r)[0], t.ravel()
    epx = []
    metric = []
    for x in test:
        xyz = points(x)
        depths = (xyz @ camera[:3, :3].T + camera[:3, 3])[:, 2, None]
        if min(depths.ravel()) <= 0:
            raise ValueError("holdout_behind_camera")
        uv = np.asarray(x["pixels"], float)
        projected = cv2.projectPoints(xyz, r, t, K, D)[0].reshape(-1, 2)
        und = cv2.undistortPoints(uv.reshape(-1, 1, 2), K, D).reshape(-1, 2)
        obs = np.column_stack((und, np.ones(len(uv)))) * depths
        metric.extend(
            np.linalg.norm(obs - (xyz @ camera[:3, :3].T + camera[:3, 3]), axis=1)
        )
        epx.extend(np.linalg.norm(uv - projected, axis=1))
    return dict(
        T_turntable_rgb=base.tolist(),
        T_tcp_wrist=np.linalg.inv(camera).tolist(),
        wrist_intrinsics=dict(
            width=size[0],
            height=size[1],
            fx=K[0, 0],
            fy=K[1, 1],
            cx=K[0, 2],
            cy=K[1, 2],
            model="BROWN_CONRADY",
            coeff=D.ravel().tolist(),
        ),
        base_holdout_errors_mm=(errors * 1000).tolist(),
        wrist_holdout_errors_px=epx,
        wrist_holdout_transverse_mm=(np.asarray(metric) * 1000).tolist(),
        camera_holdout_max_m=max(max(errors), max(metric)),
    )


def mechanical(ledger):
    """Fit independent mechanical measurements; leave unmeasured sections absent."""
    result = {}
    size = np.asarray(ledger["block_size_mm"], float)
    if size.shape == (3,) and np.isfinite(size).all() and np.min(size) > 0:
        result["block_size_m"] = (size / 1000).tolist()
    rows = ledger.get("table_points_base_mm", [])
    if rows:
        train, test = split(rows)
        pts = np.asarray([x["xyz_mm"] for x in train], float) / 1000
        if np.linalg.matrix_rank(pts - pts.mean(0)) < 2:
            raise ValueError("table_points_collinear")
        normal = np.linalg.svd(pts - pts.mean(0), full_matrices=False)[2][-1]
        if normal[2] < 0:
            normal = -normal
        d = -pts.mean(0) @ normal
        result["table_plane"] = [*normal, d]
        result["table_holdout_mm"] = [
            abs(np.dot(x["xyz_mm"], normal) + 1000 * d) for x in test
        ]
    refs = ledger.get("joint_reference_poses", [])
    if refs:
        train, test = split(refs)
        q = np.deg2rad([x["joint_deg"] for x in train])
        raw = np.asarray([x["raw"] for x in train])
        zeros = []
        scales = []
        for j in range(3):
            if np.ptp(q[:, j]) < 1.0e-4:
                raise ValueError("joint_reference_spread_required")
            scale, zero = np.polyfit(q[:, j], raw[:, j], 1)
            zeros.append(zero)
            scales.append(scale)
        result.update(
            raw_at_zero=zeros,
            raw_per_rad=scales,
            joint_holdout_raw=[
                (np.deg2rad(x["joint_deg"]) * scales + zeros - x["raw"]).tolist()
                for x in test
            ],
        )
    gauges = [
        g for g in ledger.get("gripper_gauges", []) if g["command_deg"] is not None
    ]
    errors = {}
    if gauges:
        train, test = split(gauges)
        for key, direction in (
            ("close_deg_mm", "closing"),
            ("open_deg_mm", "opening"),
            ("gap_px_mm", None),
        ):
            xkey = "command_deg" if direction else "gap_px"
            rows = [
                g for g in train if direction is None or g["direction"] == direction
            ]
            x = sorted(set(g[xkey] for g in rows))
            y = [np.median([g["gap_mm"] for g in rows if g[xkey] == v]) for v in x]
            if (
                len(x) < 2
                or not np.isfinite(x + y).all()
                or min(x + y) < 0
                or (direction and max(x) > 90)
            ):
                raise ValueError("insufficient_gauge:" + key)
            if np.any(np.diff(y) * (1 if direction else -1) >= 0):
                raise ValueError("nonmonotone_gauge:" + key)
            held = [g for g in test if direction is None or g["direction"] == direction]
            if not held or any(not x[0] <= g[xkey] <= x[-1] for g in held):
                raise ValueError("gauge_holdout_required:" + key)
            result[key] = list(map(list, zip(x, y)))
            errors[key] = [abs(np.interp(g[xkey], x, y) - g["gap_mm"]) for g in held]
        result["gauge_holdout_mm"] = errors
    if not result:
        raise ValueError("measurements_missing")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("measurements", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument(
        "--section", choices=("cameras", "mechanical"), default="cameras"
    )
    args = parser.parse_args()
    data = args.measurements.read_bytes()
    result = (fit if args.section == "cameras" else mechanical)(json.loads(data))
    result["survey_sha256"] = hashlib.sha256(data).hexdigest()
    with args.out.open("x") as f:
        json.dump(result, f, indent=2, allow_nan=False)
