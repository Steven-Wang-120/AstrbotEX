"""Local, bounded observation of committed terminal results. No control or ACK path."""
from contextvars import ContextVar
import copy
import json
import time

# Primitive binding runs synchronously on the backend worker, including ranked
# fallback. Never attach the last robot-wide action to an unrelated chat or probe.
binding_scope = ContextVar("worldstate_binding_scope", default=None)


def for_snapshot(service, frozen):
    if not service or frozen.snapshot_id == "provider-probe" or not hasattr(service, "outcomes"):
        return []
    return service.outcomes.read(frozen.versions.ex_session, frozen.goal["task_id"],
                                 {(frozen.goal["goal_id"], frozen.versions.goal_revision)})


class Outcomes:
    WINDOW_NS = 3_000_000_000

    def __init__(self, service):
        self.service = service
        self.ledger = None
        self.frames = {}

    def reset(self):
        self.frames.clear()
        self.since = time.monotonic_ns()

    def _recent(self):
        return () if self.ledger is None else self.ledger.recent_terminals()

    def observe(self, key, sample):
        # Only locally clocked, explicitly marked samples are eligible. An arrival
        # timestamp alone cannot exclude a frame buffered before the action.
        if (not sample.digest or sample.basis != "capture" or sample.data.get("annotated") is not True):
            return
        start = sample.data.get("read_started_ns", sample.sampled)
        if type(start) is not int or start > sample.sampled:
            return
        svc = self.service
        now = time.monotonic_ns()
        for stamp, _, action in self._recent():
            if not self.since <= stamp < start or now - stamp > self.WINDOW_NS:
                continue
            if action.event_seq in self.frames:
                continue
            for view in svc.views.values():
                if "ex" not in view["consumers"] or not any(
                        src["key"] == key and "image" in src["fields"] for src in view["sources"]):
                    continue
                result = svc._project(view, {key: ["image"]})
                ref = result["sources"][0]["values"]["image"]
                if ref:
                    svc._offer_images(view, "ex", result)
                    self.frames[action.event_seq] = dict(view_id=view["id"], revision=view["revision"],
                                                         ref=ref, sampled_monotonic_ns=sample.sampled,
                                                         capture_basis=sample.data.get("capture_basis", "capture"))
                    if len(self.frames) > 64:
                        del self.frames[min(self.frames)]
                    break

    def read(self, ex_session, task_id, goals):
        svc = self.service
        with svc.lock:
            svc._flush()
            now = time.monotonic_ns()
            result = []
            for stamp, task, action in reversed(self._recent()):
                if task != task_id or stamp < self.since:
                    continue
                cmd = json.loads(action.canonical_command)["command"]
                if cmd["ex_session"] != ex_session or (cmd["goal_id"], cmd["goal_revision"]) not in goals:
                    continue
                details = action.details
                message = details.get("message")
                entry = dict(task_id=task, goal_id=cmd["goal_id"], goal_revision=cmd["goal_revision"],
                             command_id=action.command_id, action_id=cmd["action_id"], owner=action.owner,
                             event_seq=action.event_seq, status=action.status, reason_code=action.reason_code,
                             message=message[:512] if isinstance(message, str) else action.reason_code or action.status,
                             terminal_snapshot_id=details["terminal_snapshot_id"], committed_monotonic_ns=stamp)
                frame = self.frames.get(action.event_seq)
                if frame:
                    try:
                        svc.image(frame["view_id"], "ex", frame["ref"])
                        if svc.views[frame["view_id"]]["revision"] != frame["revision"]:
                            raise ValueError("view_changed")
                        entry["post_action"] = dict(copy.deepcopy(frame), state="available",
                            age_ms=(now - frame["sampled_monotonic_ns"]) // 1_000_000)
                    except ValueError:
                        entry["post_action"] = {"state": "expired_or_revoked"}
                else:
                    enabled = any("ex" in v["consumers"] and any("image" in s["fields"] for s in v["sources"])
                                  for v in svc.views.values())
                    state = "pending" if now - stamp <= self.WINDOW_NS else "timeout"
                    entry["post_action"] = {"state": state if enabled else "no_image_view"}
                result.append(entry)
                if len(result) == 4:
                    break
            return result
