"""Bind a single instruction and evaluate it against fresh post-terminal measurements."""
from dataclasses import dataclass, replace
import re

from .binder import JetMaxBinder
from .models import ObservationUnavailable
from .skills import canonical


# Only these explicit single-axis absolute requests are independent of the scene.
_ABSOLUTE = re.compile(
    r"(?:(?:底座|基座|转台|大臂|小臂|肩关节|肘关节)(?:移动|旋转|转|调)?到\s*\d+\s*raw[，,\s]*(?:用时|时长)?\s*\d+\s*ms"
    r"|夹爪(?:设置|移动|开|闭合|调)?到\s*\d+\s*(?:度|°|deg))[。.]?", re.I)


def _text_only(catalog, backend, text, policy):
    return (isinstance(text, str) and _ABSOLUTE.fullmatch(text.strip()) is not None
            and not getattr(backend, "structured_only", False)
            and not getattr(backend, "require_image", False)
            and not (catalog.profile or {}).get("vlm_required_cameras")
            and not (policy or {}).get("required_sources"))


@dataclass
class JetMaxStep:
    catalog: object
    observations: object
    backend: object
    group: str
    reading: object
    epoch: int
    accepted: bytes | None = None

    @classmethod
    def capture(cls, catalog, backend, observations, group, policy=None, *, text=None):
        if group not in ("A", "C"):
            raise ValueError("invalid_group")
        reading = (observations.read(policy, include_images=False) if _text_only(catalog, backend, text, policy)
                   else observations.read(policy))
        return cls(catalog, observations, backend, group, reading, backend.epoch)

    def bind(self, text, *, structured_action=None):
        binder = JetMaxBinder(self.catalog, self.backend, asset_store=self.observations)
        original = self.reading
        model_input = original
        fresh = None

        def refresh(entry, params):
            nonlocal fresh
            if (entry["owner_plugin"] != "jetmax_joint" or
                    not (set(params) == {"target_raw", "duration_ms"} or
                         set(params) == {"mode", "target_deg"} and params["mode"] == "absolute")):
                raise ObservationUnavailable("absolute_joint_required")
            joint = entry["resources"][0].split(".")[-1]
            port = "joint_" + joint.removeprefix("arm_")
            fresh = self.observations.read(original.policy, include_images=False)
            before = original.snapshot["joints"].get(joint, {})
            after = fresh.snapshot["joints"].get(joint, {})
            if ((original.session, original.generation) != (fresh.session, fresh.generation)
                    or original.snapshot["sources"][port]["source_epoch"] != fresh.snapshot["sources"][port]["source_epoch"]
                    or any(not before.get(k) or before[k] != after.get(k) for k in ("source_epoch", "session_id"))):
                raise ObservationUnavailable("joint_identity_changed")
            self.observations.check_source(fresh, port, max_age_ms=200)
            limit = original.policy.get("max_age_ms")
            budget = dict(limit) if isinstance(limit, dict) else {port: limit}
            budget[port] = min(200, budget.get(port) if budget.get(port) is not None else 200)
            fresh = replace(fresh, policy=dict(original.policy, max_age_ms=budget))
            return fresh

        numeric = structured_action is None and _text_only(self.catalog, self.backend, text, original.policy)
        if numeric:
            # The model parses units only. Do not send camera bytes or use the
            # pre-inference snapshot as a new receipt when the model returns.
            model_input = replace(original, images={}, snapshot={})
        result = binder.bind(text, model_input, structured_action=structured_action, expected_epoch=self.epoch,
                             refresh_absolute=refresh if numeric else None)
        if result["state"] == "bound" and hasattr(binder, "selected_reading"):
            self.reading = binder.selected_reading
        if result["state"] == "bound" and fresh is not None:
            self.reading = fresh
        self.accepted = canonical(result) if result["state"] == "bound" else None
        return result

    def binder_recheck(self, binding):
        entry = self.catalog.actions[binding["action_id"]]
        binder = JetMaxBinder(self.catalog, self.backend, asset_store=self.observations)
        if self.accepted != canonical(binding):
            raise ValueError("bound_step_changed")
        import copy
        binder._validate(entry, copy.deepcopy(binding["params"]), self.reading, None)

    def verify_step(self, binding, terminal_event_id, t_done_ns, required_sources, evaluate_numeric, *, posterior=None):
        if self.group != "A" or self.accepted != canonical(binding):
            raise ValueError("unexpected_verification")
        try:
            posterior = posterior or self.observations.after(self.reading, terminal_event_id, t_done_ns, required_sources)
            checks = evaluate_numeric(binding, posterior)
        except (ObservationUnavailable, KeyError) as exc:
            return dict(verdict="unknown", reason=str(exc), terminal_event_id=terminal_event_id)
        binder = JetMaxBinder(self.catalog, self.backend, asset_store=self.observations)
        return binder.verify_step(binding["action_id"], posterior, numeric_evidence=checks,
                                  expected_epoch=self.epoch, binding=binding)
