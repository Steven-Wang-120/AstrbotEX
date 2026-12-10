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
    if mode == "gemini_only":
        return ("camera1",)
    if mode == "dual_camera":
        return ("camera1", "camera2")
    raise ValueError("invalid_vision_mode")


def frame_age_ms(profile):
    value = profile.get("max_frame_age_ms", 200)
    if type(value) is not int or not 100 <= value <= 5000:
        raise ValueError("invalid_max_frame_age_ms")
    return value
