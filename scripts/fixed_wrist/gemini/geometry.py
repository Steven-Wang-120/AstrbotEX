"""Metric depth and organized XYZ in the native depth optical frame."""

import functools
import json
from pathlib import Path

import numpy as np

MIN_Z, MAX_Z = 0.04, 1.0
FRAME = "gemini305_depth_optical_frame"


def metric(raw, mm_per_count):
    if raw.ndim != 2 or raw.dtype != np.uint16:
        raise ValueError("expected a native 16-bit depth image")
    if mm_per_count is None or not np.isfinite(mm_per_count) or mm_per_count <= 0:
        return None
    # Convert to metres after multiplication to avoid rounding at the 40 mm boundary.
    z = (raw.astype(np.float64) * mm_per_count / 1000).astype(np.float32)
    z[(raw == 0) | (raw == 65535)] = np.nan
    return z


def project_unit(x, y, coeff):
    k1, k2, p1, p2, k3, k4, k5, k6 = coeff
    r = x * x + y * y
    radial = (1 + r * (k1 + r * (k2 + r * k3))) / (1 + r * (k4 + r * (k5 + r * k6)))
    return (
        x * radial + 2 * p1 * x * y + p2 * (r + 2 * x * x),
        y * radial + p1 * (r + 2 * y * y) + 2 * p2 * x * y,
    )


@functools.lru_cache(maxsize=2)
def rays(width, height, fx, fy, cx, cy, model, coeff):
    if not np.all(np.isfinite([fx, fy, cx, cy, *coeff])) or min(fx, fy) <= 0:
        raise ValueError("invalid_depth_intrinsics")
    if model not in ("NONE", "BROWN_CONRADY", "BROWN_CONRADY_K6"):
        raise ValueError("unsupported_distortion_" + model)
    v, u = np.indices((height, width), dtype=np.float64)
    xd, yd = (u - cx) / fx, (v - cy) / fy
    x, y = xd, yd
    if model != "NONE" and any(coeff):
        for _ in range(18):
            px, py = project_unit(x, y, coeff)
            x, y = x + (xd - px), y + (yd - py)
        px, py = project_unit(x, y, coeff)
        bad = ~(np.hypot((px - xd) * fx, (py - yd) * fy) < 0.02)
        x[bad], y[bad] = np.nan, np.nan
    return np.stack([x, y, np.ones_like(x)], axis=-1).astype(np.float32)


def geometry(z, cal):
    valid = np.isfinite(z) & (z >= MIN_Z) & (z <= MAX_Z)
    if cal is None:
        return valid, None, "missing_depth_intrinsics"
    if (cal["height"], cal["width"]) != z.shape:
        return valid, None, "intrinsics_resolution_mismatch"
    try:
        unit = rays(
            cal["width"],
            cal["height"],
            cal["fx"],
            cal["fy"],
            cal["cx"],
            cal["cy"],
            cal["model"],
            tuple(cal["coeff"]),
        )
    except ValueError as exc:
        return valid, None, str(exc)
    xyz = unit * np.where(valid, z, np.nan)[:, :, None]
    xyz[~np.isfinite(xyz).all(axis=2)] = np.nan
    return valid, xyz, None


def save(directory, raw, meta, z, valid, xyz):
    import os
    import tempfile

    from PIL import Image

    directory = Path(directory)
    directory.parent.mkdir(parents=True, exist_ok=True)
    if directory.exists():
        raise FileExistsError(directory)
    with tempfile.TemporaryDirectory(dir=directory.parent) as temp:
        folder = Path(temp) / "frame"
        folder.mkdir()
        Image.fromarray(raw).save(folder / "depth16.png")
        record = dict(meta, nonzero_fraction=float(np.count_nonzero(raw) / raw.size))
        record["saturated_pixels"] = int(np.count_nonzero(raw == 65535))
        if z is not None:
            record["measured_fraction"] = float(np.isfinite(z).mean())
            np.save(folder / "depth_m.npy", z, allow_pickle=False)
            Image.fromarray((valid * 255).astype("uint8")).save(
                folder / "working_mask.png"
            )
            record["working_fraction"] = float(valid.mean())
        if xyz is not None:
            np.save(folder / "xyz_optical_m.npy", xyz, allow_pickle=False)
            pts = xyz[np.isfinite(xyz).all(axis=2)].astype("<f4")
            with (folder / "points.ply").open("wb") as f:
                f.write(
                    (
                        "ply\nformat binary_little_endian 1.0\nelement vertex "
                        + str(len(pts))
                        + "\nproperty float x\nproperty float y\nproperty float z\nend_header\n"
                    ).encode()
                )
                f.write(pts.tobytes())
        (folder / "capture.json").write_text(
            json.dumps(record, indent=2, allow_nan=False)
        )
        os.rename(folder, directory)


if __name__ == "__main__":
    import argparse

    from PIL import Image

    p = argparse.ArgumentParser(
        description="Inspect an archived 16-bit PNG; an SDK capture.json enables metric replay."
    )
    p.add_argument("png", type=Path)
    p.add_argument("output", type=Path)
    p.add_argument("--metadata", type=Path)
    a = p.parse_args()
    # Pillow also decodes 16-bit PNGs as signed int32 in mode I.
    hdr = a.png.read_bytes()[:26]
    if hdr[:8] != b"\x89PNG\r\n\x1a\n" or hdr[24:26] != bytes([16, 0]):
        p.error("expected grayscale 16-bit PNG")
    import hashlib

    raw = np.asarray(Image.open(a.png), dtype=np.uint16)
    digest = hashlib.sha256(raw.astype("<u2").tobytes()).hexdigest()
    meta = json.loads(a.metadata.read_text()) if a.metadata else {}
    if "raw_sha256" not in meta:
        # An older archive may describe a burst without identifying this frame.
        meta = {"reason": "missing_frame_scale"}
    elif meta["raw_sha256"] != digest or any(
        dim in meta and meta[dim] != size
        for dim, size in zip(("height", "width"), raw.shape)
    ):
        p.error("metadata does not match this raw frame")
    meta.update(raw_sha256=digest, height=raw.shape[0], width=raw.shape[1])
    z = metric(raw, meta.get("mm_per_count"))
    valid, xyz, reason = (
        geometry(z, meta.get("intrinsics"))
        if z is not None
        else (None, None, "missing_frame_scale")
    )
    save(a.output, raw, dict(meta, geometry_reason=reason), z, valid, xyz)
