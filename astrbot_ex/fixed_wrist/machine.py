"""Authenticated machine settings. A save cannot authorize or dispatch motion."""
import json
import os
from pathlib import Path
import tempfile
import time

from . import digest, frame_age_ms
from .bridge import ReadingSource, boot_id


def summary(root, profile):
    f = profile["fixed_wrist"]
    cameras = []
    for name, topic, label in (("camera1", "base_rgb_topic", "Gemini RGB-D"),
                               ("camera2", "wrist_rgb_topic", "腕部相机")):
        if not f.get(topic):
            continue
        primary = name == "camera1"
        calibration = (bool(f.get("T_turntable_rgb")) if primary else
                       all(f.get(k) is not None for k in
                           ("T_tcp_wrist", "wrist_intrinsics", "max_camera_skew_ms")))
        age = None
        paired = False
        try:
            row = json.loads((root / "fixed_wrist" / (name + ".json")).read_bytes())
            if (row["boot"] == boot_id() and row["identity"]["camera_id"] == name
                    and row["profile_hash"] == digest(f)):
                age = (time.monotonic_ns() - row["captured_ns"]) // 1_000_000
                paired = row.get("validated_exposure") is True
        except (OSError, ValueError, TypeError, KeyError):
            pass
        enabled = primary or f["vision_mode"] != "gemini_only"
        online = enabled and age is not None and 0 <= age <= frame_age_ms(f)
        cameras.append(dict(id=name, name=label, topic=f[topic], calibrated=calibration,
                            online=online, enabled=enabled, paired=paired and online, age_ms=age))
    return dict(ok=True, installed=True, revision=digest(profile), cameras=cameras,
                mode=f["mode"], vision_mode=f["vision_mode"], exposure=f["capture_timing_verified"],
                host=f.get("planner_host", "station"), limits=f["driver_limits"], serial=f["camera_serial"],
                preopen=f["release_deg"], lift_mm=round(f["lift_m"]*1000),
                extra_deg=f.get("contact_extra_deg", 1), hold_s=f["hold_s"])


def update(profile, body):
    from .validation import integer
    from .planner import Planner
    if not isinstance(body, dict) or set(body) != {"revision", "vision_mode", "extra_deg", "lift_mm"}:
        raise ValueError("invalid_machine_settings")
    if body["revision"] != digest(profile):
        raise ValueError("profile_changed")
    f = profile["fixed_wrist"]
    if body["vision_mode"] not in ("gemini_only", "auto", "dual_camera"):
        raise ValueError("invalid_vision_mode")
    if body["vision_mode"] == "dual_camera" and not all(
        f.get(k) for k in ("T_tcp_wrist", "wrist_intrinsics", "max_camera_skew_ms", "wrist_rgb_topic")
    ):
        raise ValueError("wrist_calibration_missing")
    f.update(vision_mode=body["vision_mode"],
             contact_extra_deg=integer(body["extra_deg"], 1, 2),
             lift_m=integer(body["lift_mm"], 16, 150) / 1000)
    profile["lift_profiles"]["table"] = [f["prelift_m"], f["lift_m"]]
    # Validate geometry only. Never mark field timing as verified when saving.
    Planner(dict(f, capture_timing_verified=True))
    return profile


def settings(server, body=None):
    adapter = getattr(server, "jetmax", None)
    if adapter is None:
        return dict(ok=True, installed=False)
    runtime = adapter.runtime
    root = Path(runtime.data_root)
    path = root / "profiles/default/jetmax_real.json"
    with server.controller._lock, adapter.lock:
        if not path.is_file():
            return dict(ok=True, installed=False)
        profile = json.loads(path.read_bytes())
        if profile.get("fixed_wrist", {}).get("target_geometry") != "rgbd":
            return dict(ok=True, installed=False)
        if body is not None:
            if server.controller.runtime.state.value not in {"idle", "ready", "finished"} or adapter.active:
                raise ValueError("stop_runtime_first")
            update(profile, body)
            source = ReadingSource(root / "fixed_wrist", profile["fixed_wrist"])
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
                tmp = Path(handle.name)
                try:
                    handle.write((json.dumps(profile, ensure_ascii=False, indent=2) + "\n").encode())
                    handle.flush()
                    os.fsync(handle.fileno())
                    os.replace(tmp, path)
                finally:
                    tmp.unlink(missing_ok=True)
            runtime.fixed_wrist_source = source
            runtime.observations.fixed_wrist_age_ms = source.max_age_ms
        return summary(root, profile)
