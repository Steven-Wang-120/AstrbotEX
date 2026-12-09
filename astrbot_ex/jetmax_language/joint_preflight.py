"""JetMax raw-servo feedback adapter for the optional bound-action checks."""
from __future__ import annotations

import json
import math

from astrbot_ex.core.decision.backends.openai_json import BindingError


class JointPreflight:
    planning_rules = (
        'For actions with joint_planning, you are the LOWER motion planner. Preserve explicit quantities '
        'and units. For clear qualitative movement, select the appropriate joint, target and duration '
        'from its current measured raw position, schema, and supplied bounds. The user has delegated '
        'unspecified motion parameters. For a gentle demonstration or wave on the fixed JetMax, prefer a '
        'small single-joint excursion and return to the measured starting position in the same ordered '
        'plan. Pick the size (larger than feedback tolerance) and time yourself. Choose a visibly small '
        'excursion relative to the measured position and the joint range for a small gesture. Use only '
        'current non-null measurements. Never substitute a posture inspection for a requested physical '
        'motion. Do not move for a read-only, negated or hypothetical request. If the state or '
        'capabilities do not support the request, return an empty actions list. '
    )

    def __init__(self, policies, snapshot):
        self.policies = policies
        self.snapshot = snapshot

    @classmethod
    def from_profile(cls, root, snapshot):
        path = root / "profiles" / "default" / "joint_planning.json"
        if not path.exists() and not path.is_symlink():
            return None
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 65536:
            raise ValueError("invalid_joint_planning_profile")
        policies = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(policies, dict) or len(policies) > 256:
            raise ValueError("invalid_joint_planning_profile")
        for policy in policies.values():
            if (not isinstance(policy, dict) or not isinstance(policy.get("source"), str)
                    or not policy["source"] or type(policy.get("max_age_ms")) is not int
                    or policy["max_age_ms"] < 0 or type(policy.get("tolerance_raw")) is not int
                    or policy["tolerance_raw"] < 0):
                raise ValueError("invalid_joint_planning_profile")
        return cls(policies, snapshot) if policies else None

    def _sample(self, policy):
        rows = self.snapshot([policy["source"]])
        for row in rows:
            if row.get("source_id") != policy["source"]:
                continue
            data = row.get("data") or {}
            age = row.get("age_ms")
            position = data.get("position_raw")
            if (type(position) is int and type(age) in (int, float) and math.isfinite(age)
                    and 0 <= age <= policy["max_age_ms"] and (row.get("health") or {}).get("status") == "ok"
                    and data.get("phase") == "idle" and data.get("control_enabled") is True):
                return position, row
            return None, row
        return None, {}

    def prepare(self, choices):
        positions = {}
        for choice in choices:
            aid = choice["action_id"]
            if aid not in self.policies:
                continue
            policy = self.policies[aid]
            pos, _ = self._sample(policy)
            bounds = choice["schema"].get("properties", {}).get("target_raw", {})
            if pos is not None and "minimum" in bounds and "maximum" in bounds and bounds["minimum"] <= pos <= bounds["maximum"]:
                positions[aid] = pos
            choice["joint_planning"] = {"idle_position_raw": positions.get(aid), "tolerance_raw": policy["tolerance_raw"]}
        return positions

    def bind(self, bindings, context):
        expected = dict(context)
        for binding in bindings:
            aid = binding["action_id"]
            if aid not in self.policies:
                continue
            if aid not in expected or type(binding["params"].get("target_raw")) is not int:
                raise BindingError("joint_planning_feedback_unavailable")
            binding["expected_joint_start_raw"] = expected[aid]
            expected[aid] = binding["params"]["target_raw"]

    def check(self, binding):
        policy = self.policies.get(binding["action_id"])
        if policy is None:
            return
        expected = binding.get("expected_joint_start_raw")
        observed, row = self._sample(policy)
        if type(expected) is not int or observed is None:
            reason = "joint_start_feedback_unavailable"
        elif abs(observed - expected) > policy["tolerance_raw"]:
            reason = "joint_start_changed"
        else:
            return
        exc = BindingError(reason)
        exc.details = {"expected_position_raw": expected, "observed_position_raw": observed,
                       "tolerance_raw": policy["tolerance_raw"], "age_ms": row.get("age_ms"),
                       "health": row.get("health"), "phase": (row.get("data") or {}).get("phase")}
        raise exc
