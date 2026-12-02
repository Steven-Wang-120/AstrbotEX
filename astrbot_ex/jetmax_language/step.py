"""Bind a single instruction and evaluate it against fresh post-terminal measurements."""
from dataclasses import dataclass

from .binder import JetMaxBinder
from .models import ObservationUnavailable
from .skills import canonical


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
    def capture(cls, catalog, backend, observations, group, policy=None):
        if group not in ("A", "C"):
            raise ValueError("invalid_group")
        return cls(catalog, observations, backend, group, observations.read(policy), backend.epoch)

    def bind(self, text, *, structured_action=None):
        binder = JetMaxBinder(self.catalog, self.backend, asset_store=self.observations)
        result = binder.bind(text, self.reading, structured_action=structured_action, expected_epoch=self.epoch)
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
