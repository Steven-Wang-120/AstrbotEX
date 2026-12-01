"""Pure read-only normalization extracted from EX jetmax_observation.py. See README."""

from __future__ import annotations

import math

from typing import Any

ARM_JOINTS = frozenset({"arm_base", "arm_shoulder", "arm_elbow"})

JOINTS = ARM_JOINTS | {"gripper"}

def _finite(value: Any) -> bool:
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False

def _time_ns(value: Any) -> int | None:
    if not isinstance(value, dict):
        return None
    sec, nano = value.get("sec"), value.get("nanosec")
    if type(sec) is not int or type(nano) is not int or sec < 0 or not 0 <= nano < 1_000_000_000:
        return None
    result = sec * 1_000_000_000 + nano
    return result if result > 0 else None

def _unknown(reason: str) -> dict:
    return {"state": "unknown", "reason": reason}

def _unsupported(reason: str) -> dict:
    return {"state": "unsupported", "reason": reason}

def normalize_joint_state(
    state: dict,
    *,
    source_epoch: str,
    received_monotonic_ns: int,
    now_monotonic_ns: int,
    max_age_ms: float,
) -> dict:
    """Convert a ROS JointState dictionary into finite, source-labelled facts.

    ``received_monotonic_ns`` is captured when this ROS message enters the local
    adapter, not when a consumer subsequently reads its cache. ``source_epoch``
    identifies the hardware process/session and must change on reconnect/restart.
    Source receipt age plus local cache age is a lower bound: unmeasured transport
    time and the sensor's internal sampling age are not reconstructed here.
    """
    if not isinstance(state, dict) or state.get("joint") not in JOINTS:
        raise ValueError("A known JetMax joint dictionary is required")
    if not isinstance(source_epoch, str) or not source_epoch.strip():
        raise ValueError("source_epoch is required")
    if not _finite(max_age_ms) or max_age_ms <= 0:
        raise ValueError("max_age_ms must be positive and finite")
    for name, value in (("received_monotonic_ns", received_monotonic_ns), ("now_monotonic_ns", now_monotonic_ns)):
        if type(value) is not int or value < 0:
            raise ValueError(f"{name} must be a nonnegative integer")

    joint = state["joint"]
    arm = joint in ARM_JOINTS
    stamp = _time_ns(state.get("received_at"))
    if stamp is None and "received_at" not in state:
        # Also accept the driver's pre-ROS snapshot shape, without guessing units.
        raw_stamp = state.get("received_wall_ns")
        stamp = raw_stamp if type(raw_stamp) is int and raw_stamp > 0 else None
    source_age = state.get("receipt_age_ms")
    reason = ""
    age, estimate = None, None
    if now_monotonic_ns < received_monotonic_ns:
        reason = "local_clock_regressed"
    elif not _finite(source_age) or source_age < 0 or source_age > received_monotonic_ns / 1_000_000:
        reason = "invalid_receipt_age"
    else:
        age = float(source_age) + (now_monotonic_ns - received_monotonic_ns) / 1_000_000
        estimate = received_monotonic_ns - round(source_age * 1_000_000)
        if estimate < 0:
            reason = "invalid_receipt_age"
            estimate = None
        elif stamp is None:
            reason = "missing_receipt_timestamp"
        elif age > max_age_ms:
            reason = "feedback_stale"
    raw = state.get("position_raw")
    if not reason and state.get("feedback_valid") is not True:
        reason = "feedback_invalid"
    if not reason and (type(raw) is not int or not -32768 <= raw <= 32767):
        reason = "invalid_position_raw"
    if not reason and state.get("error"):
        reason = "driver_error"
    valid = arm and not reason
    position = {"state": "measured", "value": raw, "unit": "raw"} if valid else _unknown(reason or "feedback_unavailable")
    if not arm:
        position = _unsupported("no_position_feedback")

    last_written = state.get("last_written_deg")
    command = ({"state": "command", "value": float(last_written), "unit": "pwm_deg"}
               if _finite(last_written) else _unknown("no_written_command"))
    if arm:
        command = _unsupported("not_pwm_joint")
    query = state.get("query_duration_ms")
    return {
        "schema": "jetmax.joint_observation.v1",
        "joint": joint,
        "session_id": state.get("session_id") if isinstance(state.get("session_id"), str) else None,
        "source_epoch": source_epoch,
        "backend": state.get("backend") if isinstance(state.get("backend"), str) else "unknown",
        "phase": state.get("phase") if isinstance(state.get("phase"), str) else "unknown",
        "goal_id": state.get("goal_id") if isinstance(state.get("goal_id"), str) else "",
        "stop_state": state.get("stop_state") if isinstance(state.get("stop_state"), str) else "unknown",
        "position_raw": position,
        "feedback_valid": valid,
        "feedback_reason": reason if arm else "no_position_feedback",
        "last_written_deg": command,
        "actual_opening_mm": _unsupported("no_opening_feedback"),
        "measured_angle_deg": _unsupported("no_calibrated_angle_feedback"),
        "command_written": state.get("command_written") is True,
        "receipt_timestamp_ns": stamp,
        "message_received_monotonic_ns": received_monotonic_ns,
        "evaluated_monotonic_ns": now_monotonic_ns,
        "estimated_receipt_monotonic_ns": estimate,
        "receipt_age_ms": age,
        "age_excludes_transport_delay": True,
        "sensor_timestamp_available": False,
        "sensor_data_age_ms": _unsupported("no_hardware_sampling_timestamp"),
        "query_duration_ms": float(query) if _finite(query) and query >= 0 else None,
        "physical_stop_confirmed": False,
    }
