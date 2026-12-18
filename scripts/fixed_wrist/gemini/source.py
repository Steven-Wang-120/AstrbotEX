"""One depth stream from a serial-selected Gemini 305 through Orbbec SDK v2."""

import hashlib
import time
import uuid

import numpy as np
from geometry import geometry, metric, project_unit, save


def calibration(profile):
    k, d = profile.get_intrinsic(), profile.get_distortion()
    return dict(
        width=k.width,
        height=k.height,
        fx=k.fx,
        fy=k.fy,
        cx=k.cx,
        cy=k.cy,
        model=d.model.name,
        coeff=[getattr(d, v) for v in ("k1", "k2", "p1", "p2", "k3", "k4", "k5", "k6")],
    )


def samples(raw, z, xyz, cal, sdk_xyz):
    h, w = raw.shape
    locations = [(w // 2, h // 2), (0, 0), (w - 1, h - 1)]
    for mask in (raw == 0, raw == 65535, np.isfinite(xyz).all(axis=2)):
        indices = np.flatnonzero(mask)
        if indices.size:
            for n in np.linspace(0, indices.size - 1, 7, dtype=int):
                y, x = divmod(int(indices[n]), w)
                locations.append((x, y))
    rows = []
    for x, y in dict.fromkeys(locations):
        pt = xyz[y, x]
        row = dict(
            x=x,
            y=y,
            raw=int(raw[y, x]),
            meters=float(z[y, x]) if np.isfinite(z[y, x]) else None,
        )
        if np.all(np.isfinite(pt)):
            ref = sdk_xyz[y, x]
            if not np.isfinite(ref).all():
                raise ValueError("nonfinite_sdk_reference")
            u, v = project_unit(pt[0] / pt[2], pt[1] / pt[2], cal["coeff"])
            row.update(
                xyz_m=pt.tolist(),
                sdk_xyz_m=ref.tolist(),
                error_m=float(np.linalg.norm(pt - ref)),
                pixel_error=float(
                    np.hypot(
                        cal["fx"] * u + cal["cx"] - x, cal["fy"] * v + cal["cy"] - y
                    )
                ),
            )
        rows.append(row)
    return rows


def frames(serial=None):
    import pyorbbecsdk as ob

    ctx = ob.Context()
    ctx.set_uvc_backend_type(ob.OBUvcBackendType.V4L2)
    devices = ctx.query_devices()
    matches = []
    for i in range(devices.get_count()):
        if devices.get_device_pid_by_index(i) != 0x0840:
            continue
        dev = devices.get_device_by_index(i)
        info = dev.get_device_info()
        if serial is None or info.get_serial_number() == serial:
            matches.append((dev, info))
    if len(matches) != 1:
        raise RuntimeError("expected_one_gemini305_found_" + str(len(matches)))
    dev, info = matches[0]
    pipe = ob.Pipeline(dev)
    profiles = pipe.get_stream_profile_list(ob.OBSensorType.DEPTH_SENSOR)
    config = ob.Config()
    config.enable_stream(
        profiles.get_video_stream_profile(640, 480, ob.OBFormat.Y16, 10)
    )
    epoch = uuid.uuid4().hex
    pipe.start(config)
    try:
        last = time.monotonic()
        while True:
            group = pipe.wait_for_frames(700)
            frame = group.get_depth_frame() if group else None
            if not frame:
                if time.monotonic() - last > 4:
                    raise RuntimeError("depth_stream_stale")
                continue
            last = time.monotonic()
            profile = frame.get_stream_profile().as_video_stream_profile()
            w, h = frame.get_width(), frame.get_height()
            raw = np.frombuffer(frame.get_data(), dtype="<u2").reshape(h, w).copy()
            try:
                scale = float(frame.get_depth_scale())
                if not np.isfinite(scale) or scale <= 0:
                    scale = None
            except (RuntimeError, ob.OBError):
                scale = None
            try:
                cal = calibration(profile)
            except (RuntimeError, ob.OBError):
                cal = None
            meta = dict(
                origin="gemini305",
                serial=info.get_serial_number(),
                firmware=info.get_firmware_version(),
                source_epoch=epoch,
                frame_number=frame.get_index(),
                stamp_ns=frame.get_system_timestamp_us() * 1000,
                device_timestamp_us=frame.get_timestamp_us(),
                width=w,
                height=h,
                mm_per_count=scale,
                stamp_source="Orbbec system timestamp",
                intrinsics=cal,
                format="Z16",
            )
            z = metric(raw, scale)
            valid, xyz, reason = (
                geometry(z, cal)
                if z is not None
                else (None, None, "missing_frame_scale")
            )
            meta["geometry_reason"] = reason
            yield raw, meta, z, valid, xyz, group
    finally:
        pipe.stop()


def capture(directory, frame):
    raw, meta, z, valid, xyz, group = frame
    meta = dict(
        meta, raw_sha256=hashlib.sha256(raw.astype("<u2").tobytes()).hexdigest()
    )
    if xyz is not None:
        import pyorbbecsdk as ob

        filt = ob.PointCloudFilter()
        filt.set_create_point_format(ob.OBFormat.POINT)
        cloud = filt.process(group).as_points_frame()
        sdk_xyz = np.frombuffer(cloud.get_data(), np.float32).reshape(xyz.shape) * (
            cloud.get_position_value_scale() / 1000
        )
        meta["samples"] = samples(raw, z, xyz, meta["intrinsics"], sdk_xyz)
        evidence = [r for r in meta["samples"] if "error_m" in r]
        meta["sdk_geometry_pass"] = bool(evidence) and all(
            r["error_m"] < 0.0002 and r["pixel_error"] < 0.1 for r in evidence
        )
    save(directory, raw, meta, z, valid, xyz)
