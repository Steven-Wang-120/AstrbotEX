"""Results exchanged at the single-step binding and verification boundary."""


class ObservationUnavailable(LookupError):
    pass


class StepProblem(ValueError):
    def __init__(self, state, reason):
        self.state = state
        self.reason = reason
        super().__init__(reason)


def binding_result(catalog, reading, state, reason=None, action_id=None, params=None, evidence=()):
    return {"state": state, "reason": reason, "action_id": action_id, "params": params,
            "versions": catalog.versions,
            "evidence_refs": list(evidence), "can_wait": state == "wait_observation"}
