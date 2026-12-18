"""Fixed-wrist measurement and control contracts."""

import json
import hashlib


def digest(value):
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
    ).hexdigest()


def active_cameras(profile):
    mode = profile.get("vision_mode", "dual_camera")
    if mode in ("gemini_only", "auto"):
        return ("camera1",)
    if mode == "dual_camera":
        return ("camera1", "camera2")
    raise ValueError("invalid_vision_mode")


def frame_age_ms(profile):
    value = profile.get("max_frame_age_ms", 200)
    if type(value) is not int or not 100 <= value <= 5000:
        raise ValueError("invalid_max_frame_age_ms")
    return value


def capture_cameras(profile):
    """Automatic mode subscribes to the wrist without making it a motion dependency."""
    if profile.get("vision_mode") == "auto" and profile.get("wrist_rgb_topic"):
        return ("camera1", "camera2")
    return active_cameras(profile)


def optional_fields(profile):
    optional = set()
    if len(active_cameras(profile)) == 1:
        optional.update(("T_tcp_wrist", "wrist_intrinsics", "max_wrist_correction_m",
                         "max_camera_skew_ms", "wrist_device", "wrist_rgb_topic",
                         "wrist_header_frame", "gap_px_mm", "open_deg_mm"))
        if not profile.get("require_closing_gap_check", False):
            optional.add("gap_error_mm")
    if profile.get("target_geometry") == "rgbd":
        optional.update(("block_size_m", "target_shape", "open_deg_mm", "gap_px_mm",
                         "max_wrist_correction_m", "gap_error_mm"))
    return optional
