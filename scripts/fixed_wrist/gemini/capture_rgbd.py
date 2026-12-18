"""Freeze three synchronized Gemini 305 RGB/depth observations with factory D-to-C calibration."""

from collections import deque
import argparse
import hashlib
import json
import os
import tempfile
import time
import uuid
from pathlib import Path

import cv2
import numpy as np
from geometry import metric, project_unit, rays
from source import calibration


def raw_depth(frame):
    return np.frombuffer(frame.get_data(), "<u2").reshape(
        frame.get_height(), frame.get_width()
    )


def factory_align(raw, scale, depth_cal, color_cal, rotation, translation_mm):
    """Z-buffer the native samples after transformation into the RGB optical frame."""
    if (depth_cal["height"], depth_cal["width"]) != raw.shape:
        raise ValueError("native depth dimensions differ from calibration")
    rotation = np.asarray(rotation, dtype=np.float64).reshape(3, 3)
    translation_m = np.asarray(translation_mm, dtype=np.float64).reshape(3) / 1000
    if (
        not np.allclose(rotation.T @ rotation, np.eye(3), atol=1e-4)
        or not np.isclose(np.linalg.det(rotation), 1.0, atol=1e-4)
        or not np.isfinite(translation_m).all()
    ):
        raise ValueError("invalid factory D-to-C transform")
    z = metric(raw, scale)
    if z is None:
        raise ValueError("missing depth scale")
    ds = depth_cal
    unit = rays(
        ds["width"],
        ds["height"],
        ds["fx"],
        ds["fy"],
        ds["cx"],
        ds["cy"],
        ds["model"],
        tuple(ds["coeff"]),
    )
    ok = np.isfinite(z) & np.isfinite(unit).all(axis=2)
    points = (unit[ok] * z[ok, None]) @ rotation.T + translation_m
    points = points[points[:, 2] > 0]
    cs = color_cal
    if cs["model"] not in ("NONE", "BROWN_CONRADY", "BROWN_CONRADY_K6"):
        raise ValueError("unsupported RGB distortion " + cs["model"])
    coeff = [0.0] * 8 if cs["model"] == "NONE" else cs["coeff"]
    x, y = project_unit(points[:, 0] / points[:, 2], points[:, 1] / points[:, 2], coeff)
    u = np.rint(x * cs["fx"] + cs["cx"])
    v = np.rint(y * cs["fy"] + cs["cy"])
    inside = (u >= 0) & (u < cs["width"]) & (v >= 0) & (v < cs["height"])
    raster = np.full((cs["height"], cs["width"]), np.inf, "f4")
    np.minimum.at(
        raster, (v[inside].astype(int), u[inside].astype(int)), points[inside, 2]
    )
    raster[~np.isfinite(raster)] = np.nan
    return raster


def aligned_depth(group, color_profile, reference, sdk_filter, scale):
    """Use SDK D2C when the factory projection confirms color-frame axial depth."""
    if sdk_filter is None:
        return reference, {
            "method": "factory_d2c_zbuffer",
            "sdk_reason": "filter_unavailable",
        }
    try:
        sdk_filter.set_align_to_stream_profile(color_profile)
        aligned = sdk_filter.process(group).as_frame_set().get_depth_frame()
        candidate = metric(raw_depth(aligned), aligned.get_depth_scale())
        if candidate is None or candidate.shape != reference.shape:
            raise ValueError("aligned image dimensions or scale incorrect")
        overlap = np.isfinite(candidate) & np.isfinite(reference)
        support = max(1, int(np.isfinite(reference).sum()))
        if overlap.sum() < max(32, support * 0.50):
            raise ValueError("insufficient support for SDK geometry check")
        # Agreement within quantization tolerance on shared support proves the reported convention.
        err = np.abs(candidate[overlap] - reference[overlap])
        q95 = float(np.quantile(err, 0.95))
        detail = {"sdk_overlap": int(overlap.sum()), "sdk_p95_z_error_m": q95}
        if q95 <= max(0.001, 1.5 * scale / 1000):
            return candidate, dict(detail, method="sdk_align_color")
        return reference, dict(
            detail, method="factory_d2c_zbuffer", sdk_reason="z_disagreement"
        )
    except Exception as exc:
        return reference, {"method": "factory_d2c_zbuffer", "sdk_reason": str(exc)}


def decode_color(frame):
    width, height = frame.get_width(), frame.get_height()
    data = np.frombuffer(frame.get_data(), "u1")
    fmt = frame.get_format().name
    if fmt in ("MJPG", "MJPEG"):
        bgr = cv2.imdecode(data, cv2.IMREAD_COLOR)
    elif fmt in ("RGB", "RGB888", "BGR", "BGR888"):
        bgr = data.reshape(height, width, 3)
        if fmt.startswith("RGB"):
            bgr = cv2.cvtColor(bgr, cv2.COLOR_RGB2BGR)
    elif fmt in ("YUY2", "YUYV", "UYVY"):
        code = cv2.COLOR_YUV2BGR_UYVY if fmt == "UYVY" else cv2.COLOR_YUV2BGR_YUY2
        bgr = cv2.cvtColor(data.reshape(height, width, 2), code)
    else:
        raise ValueError("unsupported RGB encoding " + fmt)
    if bgr is None or bgr.shape != (height, width, 3):
        raise ValueError("RGB image dimensions differ from profile")
    return bgr, data, fmt


def preview(bgr, z):
    """Magenta edges on native RGB. Mark measured discontinuities of 20 mm or more."""
    mask = np.zeros(z.shape, bool)
    for dim in (0, 1):
        delta = np.abs(np.diff(z, axis=dim)) >= 0.02
        if dim == 0:
            mask[:-1] |= delta
        else:
            mask[:, :-1] |= delta
    out = bgr.copy()
    out[mask] = (255, 0, 255)
    return out


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def save_pair(path, color, group, epoch, serial, firmware, sdk_filter, clock):
    depth = group.get_depth_frame()
    cp = color.get_stream_profile().as_video_stream_profile()
    dp = depth.get_stream_profile().as_video_stream_profile()
    cc, dc = calibration(cp), calibration(dp)
    bgr, data, fmt = decode_color(color)
    if (cc["height"], cc["width"]) != bgr.shape[:2]:
        raise ValueError("RGB calibration dimensions mismatch")
    scale = float(depth.get_depth_scale())
    ext = dp.get_extrinsic_to(cp)
    rotation = np.asarray(ext.rot, dtype=float).reshape(3, 3)
    translation = np.asarray(ext.transform, dtype=float).reshape(3)
    raw = raw_depth(depth)
    ref = factory_align(raw, scale, dc, cc, rotation, translation)
    group_color = group.get_color_frame()
    same_group = (
        group_color.get_index() == color.get_index()
        and group_color.get_system_timestamp_us() == color.get_system_timestamp_us()
    )
    if same_group:
        z, registration = aligned_depth(group, cp, ref, sdk_filter, scale)
    else:
        z, registration = (
            ref,
            {"method": "factory_d2c_zbuffer", "sdk_reason": "different_framesets"},
        )
    if not np.isfinite(z).any():
        raise ValueError("no registered pixels")
    system_stamps = [f.get_system_timestamp_us() * 1000 for f in (color, depth)]
    rgb_stamp, depth_stamp = [frame_time(f, clock) * 1000 for f in (color, depth)]
    record = dict(
        schema_version=1,
        origin="gemini305",
        serial=serial,
        firmware=firmware,
        source_epoch=epoch,
        stamp_ns=rgb_stamp,
        rgb_stamp_ns=rgb_stamp,
        depth_stamp_ns=depth_stamp,
        stamp_source=clock,
        timestamp_basis=(
            "Orbbec device timestamp (us)"
            if clock == "device"
            else "Orbbec system timestamp (us); device time unavailable"
        ),
        same_sdk_frameset=same_group,
        rgb_system_ns=system_stamps[0],
        depth_system_ns=system_stamps[1],
        rgb_device_us=color.get_timestamp_us(),
        depth_device_us=depth.get_timestamp_us(),
        rgb_frame=color.get_index(),
        depth_frame=depth.get_index(),
        rgb_format=fmt,
        frame_key=f"{serial}/{epoch}/{color.get_index()}-{depth.get_index()}",
        mm_per_count=scale,
        rgb_intrinsics=cc,
        depth_intrinsics=dc,
        depth_to_rgb={
            "rotation": rotation.tolist(),
            "translation_mm": translation.tolist(),
        },
        depth_space="rgb_optical_z_m",
        registration=registration,
        valid_fraction=float(np.isfinite(z).mean()),
        working_fraction=float(((z >= 0.04) & (z <= 1.0)).mean()),
    )
    path.mkdir()
    for name, image in (
        ("rgb.png", bgr),
        ("depth16.png", raw),
        ("registration.png", preview(bgr, z)),
    ):
        if not cv2.imwrite(str(path / name), image):
            raise OSError("failed to save " + name)
    if fmt in ("MJPG", "MJPEG"):
        (path / "rgb.jpg").write_bytes(data.tobytes())
    else:
        (path / "rgb_native.bin").write_bytes(data.tobytes())
        if not cv2.imwrite(str(path / "rgb.jpg"), bgr, [cv2.IMWRITE_JPEG_QUALITY, 95]):
            raise OSError("failed to save RGB JPEG")
    np.save(path / "depth_m.npy", z, allow_pickle=False)
    record["sha256"] = {p.name: sha(p) for p in sorted(path.iterdir())}
    (path / "capture.json").write_text(
        json.dumps(record, indent=2, allow_nan=False) + "\n"
    )


def frame_time(frame, clock):
    return (
        frame.get_timestamp_us()
        if clock == "device"
        else frame.get_system_timestamp_us()
    )


def progressing(frames):
    times = [f.get_timestamp_us() for f in frames]
    return len(times) >= 3 and min(times) > 0 and np.all(np.diff(times) > 0)


def video_profiles(pipe, sensor_type):
    profiles = pipe.get_stream_profile_list(sensor_type)
    return [profiles[i].as_video_stream_profile() for i in range(len(profiles))]


def run(out, serial, timeout):
    import pyorbbecsdk as ob

    ctx = ob.Context()
    ctx.set_uvc_backend_type(ob.OBUvcBackendType.V4L2)
    devices = ctx.query_devices()
    matches = []
    seen = []
    for index in range(devices.get_count()):
        pid = devices.get_device_pid_by_index(index)
        if pid != 0x0840:
            continue
        candidate = devices.get_device_by_index(index)
        detected = candidate.get_device_info().get_serial_number()
        seen.append(detected)
        if detected == serial:
            matches.append(candidate)
    if len(matches) != 1:
        raise RuntimeError(f"expected one Gemini 305 {serial}, detected serials {seen}")
    device = matches[0]
    pipe = ob.Pipeline(device)
    dp = video_profiles(pipe, ob.OBSensorType.DEPTH_SENSOR)
    cp = video_profiles(pipe, ob.OBSensorType.COLOR_SENSOR)
    formats = (
        "MJPG",
        "MJPEG",
        "RGB",
        "BGR",
        "RGB888",
        "BGR888",
        "YUYV",
        "YUY2",
        "UYVY",
    )
    pairs = [
        (c, d)
        for c in cp
        for d in dp
        if c.get_format().name in formats
        and d.get_format().name == "Y16"
        and d.get_width() == 640
        and d.get_height() == 480
        and c.get_fps() == d.get_fps()
        and c.get_fps() > 0
    ]
    pairs.sort(
        key=lambda pair: (
            abs(pair[0].get_width() - 640) + abs(pair[0].get_height() - 480),
            abs(pair[0].get_fps() - 10),
            formats.index(pair[0].get_format().name),
        )
    )
    if not pairs:
        raise RuntimeError(f"no compatible profiles; color={cp} depth={dp}")
    errors = []
    for c, d in pairs:
        config = ob.Config()
        config.enable_stream(d)
        config.enable_stream(c)
        config.set_frame_aggregate_output_mode(
            ob.OBFrameAggregateOutputMode.FULL_FRAME_REQUIRE
        )
        try:
            pipe.enable_frame_sync()
            pipe.start(config)
            break
        except ob.OBError as exc:
            errors.append(str(exc))
    else:
        raise RuntimeError(f"could not start synchronized profiles: {errors}")
    try:
        print(f"profiles color={c} depth={d}", flush=True)
        try:
            align = ob.AlignFilter(ob.OBStreamType.COLOR_STREAM)
            align.set_match_target_resolution(True)
        except ob.OBError:
            align = None
        epoch = uuid.uuid4().hex
        warmup = time.monotonic() + 2
        deadline = warmup + timeout
        previous = [0, 0]
        colors = deque(maxlen=4)
        depths = deque(maxlen=4)
        primary_clock = None
        skews = []
        count = 0
        while time.monotonic() < deadline and count < 3:
            group = pipe.wait_for_frames(500)
            if not group or time.monotonic() < warmup:
                continue
            cframe, dframe = group.get_color_frame(), group.get_depth_frame()
            if not cframe or not dframe:
                continue
            # Firmware can aggregate one stream a frame late. Pair actual exposures
            # from the same device/epoch and retain the native depth group for D2C.
            colors.append(cframe)
            depths.append(group)
            if len(colors) < 4:
                continue
            if primary_clock is None:
                primary_clock = (
                    "device"
                    if (
                        progressing(colors)
                        and progressing([g.get_depth_frame() for g in depths])
                    )
                    else "system"
                )
                print(
                    "pairing clock",
                    primary_clock,
                    "RGB and depth (device_us, system_us)",
                    [
                        (f.get_timestamp_us(), f.get_system_timestamp_us())
                        for f in (cframe, dframe)
                    ],
                    flush=True,
                )
            pairs = [
                (c, g)
                for c in colors
                for g in depths
                if frame_time(c, primary_clock) - previous[0] >= 1_000_000
                and frame_time(g.get_depth_frame(), primary_clock) - previous[1]
                >= 1_000_000
            ]
            if not pairs:
                continue
            selected, depgroup = min(
                pairs,
                key=lambda pair: abs(
                    frame_time(pair[0], primary_clock)
                    - frame_time(pair[1].get_depth_frame(), primary_clock)
                ),
            )
            rgbstamp = frame_time(selected, primary_clock)
            depstamp = frame_time(depgroup.get_depth_frame(), primary_clock)
            skew = abs(rgbstamp - depstamp)
            skews.append(skew)
            if skew > 20_000:
                continue
            count += 1
            save_pair(
                out / f"frame-{count:03}",
                selected,
                depgroup,
                epoch,
                serial,
                device.get_device_info().get_firmware_version(),
                align,
                primary_clock,
            )
            previous = [rgbstamp, depstamp]
            print(f"saved frame-{count:03} RGB={rgbstamp} D={depstamp}", flush=True)
        if count != 3:
            raise RuntimeError(
                f"only {count} eligible pairs; selected-clock timestamp skews (us) {skews[-20:]}"
            )
    finally:
        pipe.stop()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("out", type=Path)
    p.add_argument("--serial", default="CV2TC510009H")
    p.add_argument("--timeout", type=float, default=45)
    a = p.parse_args()
    if a.out.exists():
        p.error("output directory already exists")
    a.out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=a.out.parent) as staging:
        directory = Path(staging) / "rgbd"
        directory.mkdir()
        run(directory, a.serial, a.timeout)
        os.rename(directory, a.out)
