"""Measure a visible rectangular sub-grid in the original image optical frame."""

import argparse
import hashlib
import json
from pathlib import Path

import cv2
import numpy as np


def detect(image, roi):
    x, y, right, bottom = roi
    if not (0 <= x < right <= image.shape[1] and 0 <= y < bottom <= image.shape[0]):
        raise ValueError("ROI outside original image")
    gray = cv2.cvtColor(image[y:bottom, x:right], cv2.COLOR_BGR2GRAY)
    flags = cv2.CALIB_CB_LARGER | cv2.CALIB_CB_EXHAUSTIVE | cv2.CALIB_CB_ACCURACY
    ok, corners, meta = cv2.findChessboardCornersSBWithMeta(gray, (4, 3), flags)
    if not ok:
        return None
    grid = corners.reshape(*meta.shape, 2).astype(np.float64) + [x, y]
    # Put the more horizontal axis along columns. The origin identifies
    # this visible sub-grid only, since an unmarked partial board can repeat.
    across = grid[:, -1].mean(0) - grid[:, 0].mean(0)
    down = grid[-1].mean(0) - grid[0].mean(0)
    if abs(across[0]) / np.linalg.norm(across) < abs(down[0]) / np.linalg.norm(down):
        grid = grid.transpose(1, 0, 2)
    if grid[:, -1, 0].mean() < grid[:, 0, 0].mean():
        grid = grid[:, ::-1]
    if grid[-1, :, 1].mean() < grid[0, :, 1].mean():
        grid = grid[::-1]
    return np.ascontiguousarray(grid)


def distances(grid):
    return np.concatenate(
        [np.linalg.norm(np.diff(grid, axis=axis), axis=-1).ravel() for axis in (0, 1)]
    )


def describe(samples):
    samples = np.asarray(samples)
    good = samples[np.isfinite(samples)]
    if not good.size:
        return {"count": 0}
    return dict(
        count=int(good.size),
        median=float(np.median(good)),
        p05=float(np.percentile(good, 5)),
        p95=float(np.percentile(good, 95)),
    )


def evaluate(grid, spacing, image_path, intrinsics=None, depth=None):
    rows, cols = grid.shape[:2]
    yy, xx = np.indices((rows, cols))
    uv = grid.reshape(-1, 2)
    xyz = (
        np.stack([xx, yy, np.zeros_like(xx)], axis=-1).astype(np.float64).reshape(-1, 3)
        * spacing
    )
    result = dict(
        rows=rows,
        columns=cols,
        pixels=grid.tolist(),
        edge_px=describe(distances(grid)),
        origin="top-left of this visible subgrid in native image; unmarked board",
    )
    if intrinsics is None:
        h, _ = cv2.findHomography(xyz[:, :2], uv, method=0)
        fit = cv2.perspectiveTransform(xyz[None, :, :2].copy(), h)[0]
        result.update(
            planar_fit_error_px=describe(np.linalg.norm(fit - uv, axis=1)),
            camera_pose=None,
            reason="wrist_intrinsics_unmeasured",
        )
        return result
    k = intrinsics
    camera = np.array(
        [[k["fx"], 0, k["cx"]], [0, k["fy"], k["cy"]], [0, 0, 1]], np.float64
    )
    dist = np.array(k["coeff"], np.float64)
    solutions = cv2.solvePnPGeneric(xyz, uv, camera, dist, flags=cv2.SOLVEPNP_IPPE)
    if not solutions[0]:
        raise ValueError(f"cannot solve planar pose for {image_path}")

    def project(r, t):
        return cv2.projectPoints(xyz, r, t, camera, dist)[0].reshape(-1, 2)

    options = [
        (r, t)
        for r, t in zip(solutions[1], solutions[2])
        if np.min((xyz @ cv2.Rodrigues(r)[0].T + t.ravel())[:, 2]) > 0
    ]
    if not options:
        raise ValueError("no positive-depth planar pose")
    r, t = min(options, key=lambda p: np.mean((project(*p) - uv) ** 2))
    r, t = cv2.solvePnPRefineLM(xyz, uv, camera, dist, r.copy(), t.copy())
    rot = cv2.Rodrigues(r)[0]
    predicted = xyz @ rot.T + t.ravel()
    error = np.linalg.norm(project(r, t) - uv, axis=1)
    result.update(
        T_rgb_optical_from_subgrid=dict(
            rotation=rot.tolist(), translation_mm=t.ravel().tolist()
        ),
        fitted_corner_rms_px=float(np.sqrt(np.mean(error**2))),
        fitted_corner_error_px=describe(error),
    )
    if depth is not None:
        z = []
        for u, v in np.rint(uv).astype(int):
            patch = depth[max(0, v - 2) : v + 3, max(0, u - 2) : u + 3]
            valid = patch[np.isfinite(patch) & (patch > 0)]
            z.append(1000 * np.median(valid) if valid.size >= 5 else np.nan)
        z = np.array(z)
        rays = cv2.undistortPoints(uv[:, None], camera, dist).reshape(-1, 2)
        cloud = np.column_stack([rays, np.ones(len(rays))]) * z[:, None]
        result.update(
            depth_sampling="5x5 median of registered optical Z, at least 5 finite positive pixels",
            measured_z_mm=[float(v) if np.isfinite(v) else None for v in z],
            predicted_z_mm=predicted[:, 2].tolist(),
            depth_minus_pnp_z_mm=describe(z - predicted[:, 2]),
            absolute_depth_error_mm=describe(np.abs(z - predicted[:, 2])),
            measured_grid_edge_mm=describe(distances(cloud.reshape(rows, cols, 3))),
        )
    return result


def run(inputs, out):
    spec = json.loads(inputs.read_text())
    spacing = float(spec["square_mm"])
    if not np.isfinite(spacing) or spacing <= 0:
        raise ValueError("square_mm must be positive")
    cv2.setNumThreads(2)
    out.mkdir(parents=True, exist_ok=False)
    for item in spec["frames"]:
        path = (inputs.parent / item["image"]).resolve()
        image = cv2.imread(str(path))
        if image is None:
            raise ValueError(str(path))
        capture = (
            json.loads((path.parent / "capture.json").read_text())
            if item.get("rgbd")
            else None
        )
        sha = hashlib.sha256(path.read_bytes()).hexdigest()
        depth = None
        if capture:
            if (
                sha != capture["sha256"][path.name]
                or capture["depth_space"] != "rgb_optical_z_m"
            ):
                raise ValueError("RGB-D identity or depth frame mismatch")
            dp = path.parent / "depth_m.npy"
            if (
                hashlib.sha256(dp.read_bytes()).hexdigest()
                != capture["sha256"][dp.name]
            ):
                raise ValueError("depth hash mismatch")
            depth = np.load(dp, allow_pickle=False)
            k = capture["rgb_intrinsics"]
            if (k["height"], k["width"]) != image.shape[
                :2
            ] or depth.shape != image.shape[:2]:
                raise ValueError("RGB-D size mismatch")
        record = dict(
            id=item["id"],
            image=item["image"],
            sha256=sha,
            size_wh=list(image.shape[1::-1]),
            square_mm=spacing,
            frame_key=capture["frame_key"] if capture else item["frame_key"],
            faces={},
        )
        overlay = image.copy()
        for label, roi in item["rois"].items():
            grid = detect(image, roi)
            if grid is None:
                record["faces"][label] = dict(detected=False, roi=roi)
                continue
            data = evaluate(
                grid,
                spacing,
                path,
                capture["rgb_intrinsics"] if capture else None,
                depth,
            )
            if capture and data["fitted_corner_rms_px"] > spec["max_pnp_rms_px"]:
                record["faces"][label] = dict(
                    detected=True,
                    roi=roi,
                    metric_pose_usable=False,
                    reason="subgrid_reprojection_error",
                    fitted_corner_rms_px=data["fitted_corner_rms_px"],
                    pixels=data["pixels"],
                )
                continue
            record["faces"][label] = dict(
                detected=True, roi=roi, metric_pose_usable=bool(capture), **data
            )
            for row in grid:
                cv2.polylines(
                    overlay,
                    [np.rint(row).astype(np.int32)],
                    False,
                    (80, 220, 40),
                    1,
                    cv2.LINE_AA,
                )
            for col in grid.transpose(1, 0, 2):
                cv2.polylines(
                    overlay,
                    [np.rint(col).astype(np.int32)],
                    False,
                    (255, 180, 40),
                    1,
                    cv2.LINE_AA,
                )
            for point in grid.reshape(-1, 2):
                cv2.circle(
                    overlay,
                    tuple(np.rint(point).astype(int)),
                    2,
                    (0, 220, 255),
                    -1,
                    cv2.LINE_AA,
                )
            origin = tuple(np.rint(grid[0, 0]).astype(int))
            cv2.circle(overlay, origin, 4, (0, 0, 230), 2)
            cv2.putText(
                overlay,
                label,
                origin,
                cv2.FONT_HERSHEY_SIMPLEX,
                0.43,
                (20, 20, 220),
                1,
                cv2.LINE_AA,
            )
        (out / (item["id"] + ".json")).write_text(
            json.dumps(record, indent=2, allow_nan=False)
        )
        if not cv2.imwrite(str(out / (item["id"] + ".jpg")), overlay):
            raise OSError("overlay write failed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("inputs", type=Path)
    parser.add_argument("out", type=Path)
    a = parser.parse_args()
    run(a.inputs, a.out)
