"""Automatic review of a stopped decision step. Runs on the decision worker."""
from __future__ import annotations

import copy
import time
from dataclasses import dataclass

from ..actions.models import ActionStatus as Status, TERMINAL_STATUSES
from .recovery_report import ReportJob, evidence

UNCERTAIN = {Status.UNKNOWN, Status.TIMED_OUT, Status.FAILED}
FAULTS = UNCERTAIN | {Status.REJECTED}
RETRY_LIMIT = 2
OBSERVATION_SECONDS = 3.0
PENDING = "action_recovery_pending"


@dataclass(frozen=True)
class Incident:
    goal: object
    epoch: int
    commands: tuple
    versions: tuple
    retiring: bool = False
    not_before: float = 0.0


def _observation_deadline(failed):
    """Credit elapsed observation time once. Only the dispatcher can prove a stop."""
    remaining = 0.0
    for row, _ in failed:
        window = row.details.get("stop_window")
        elapsed = window.get("elapsed_ms", 0) if isinstance(window, dict) else 0
        if type(elapsed) not in (int, float) or not 0 <= elapsed <= 60000:
            elapsed = 0
        remaining = max(remaining, OBSERVATION_SECONDS - elapsed / 1000)
    return time.monotonic() + remaining


def _versions(service):
    a = service.actions
    return (service.config_revision, a._config_revision, a._environment_revision,
            service.catalog.snapshot().revision, a.control_mode, a._runtime_state)


class ActionRecovery:
    def __init__(self, service):
        self.service = service
        self.pending = None
        self.revision = None
        self.handled = set()
        self.last = None
        self.notice = None
        self.job = None
        self.reporting = False

    def start_report(self, goal, terminal=None):
        """Called under the service lock. No provider I/O in the control path."""
        s, report = self.service, self.last
        row = next((r for r in s._rows if r.command_id == report["command_id"]), None)
        supported = callable(getattr(s.backend, "request_step_json", None))
        facts = evidence(s, row, report) if row is not None else {}
        self.job = ReportJob(goal, s.goals.gate_epoch, report, facts, terminal,
                             time.monotonic() + 5, done=not supported)
        s._condition.notify_all()

    def run_report(self, job, backend):
        try:
            text = job.generate(backend)
        except Exception:
            text = None
        with self.service._condition:
            self.reporting = False
            if self.job is job:
                job.text, job.done = text, True
            self.service._condition.notify_all()

    def publish_ready(self):
        s = self.service
        with s._condition:
            job = self.job
            if job is None:
                return
            if (s._closed or s.goals.gate_epoch != job.epoch or s.goals.active != job.goal
                    or self.last is not job.report or s.goals.pending_replace is not None):
                self.job = None
                return
            if not job.done and time.monotonic() < job.deadline:
                return
            self.job = None
            # No model, invalid output or deadline: explicitly unavailable. Never
            # synthesize a claim about the hardware or forward the input instead.
            job.report["robot_state"] = {"summary": job.text, "language": "en"}
            pipeline = s._pipeline_for(job.goal)
            if pipeline is not None and pipeline.owns(job.goal) and pipeline.steps:
                pipeline.steps[-1]["action_recovery"] = copy.deepcopy(job.report)
            if job.terminal is None:
                if self.pending and self.current(self.pending) and not self.pending.retiring:
                    self.notice = (job.goal, copy.deepcopy(job.report))
                return
            if s.goals._terminal_stop != job.terminal:
                return
        s._finish_proven_terminal(job.terminal)

    def current(self, incident):
        s = self.service
        return (self.pending is incident and not s._closed and s.goals.gate_epoch == incident.epoch
                and (s.goals.reason == PENDING or incident.retiring) and s.goals.phase == "blocked"
                and s.goals.active == incident.goal and s.goals.pending_replace is None)

    def hold_cancel(self, terminal):
        s = self.service
        if s.goals.wait_for_cancel_proof(terminal):
            self.pending = Incident(terminal[0], terminal[1], (), (), retiring=True)
            self.notice = None

    def stop_requested(self):
        """A newer stop/cancel supersedes the retry, but still needs the same proof."""
        s, old = self.service, self.pending
        if (old is not None and old.epoch != s.goals.gate_epoch
                and s.goals.phase == "blocked" and s.goals.active == old.goal
                and s.goals.pending_replace is None):
            self.pending = Incident(old.goal, s.goals.gate_epoch, old.commands, old.versions, retiring=True)

    def observe(self):
        """Called under the service lock. No DB reads or transport waits here."""
        s = self.service
        goal, _, phase = s.goals.current()
        if self.pending is not None:
            if self.current(self.pending):
                # A late committed proof wakes the same incident after the bounded
                # stop attempts. No repeated cancellation or model calls while waiting.
                if (not s._stop_pending and s._stop_operation["state"] == "failed"
                        and not s._stop_error.startswith("action_recovery_fenced")
                        and all(r.status in TERMINAL_STATUSES and not r.held_resources and
                                (r.status not in UNCERTAIN or r.command_id in s._proven_uncertain)
                                for r in s._rows)):
                    s._queue_stop()
                elif (not s._stop_pending and s._stop_operation["state"] == "failed"
                      and time.monotonic() >= self.pending.not_before):
                    self.waiting(self.pending)
                return True
            self.pending = None
        if self.revision != s.goals.revision:
            self.revision = s.goals.revision
            self.handled.clear()
        if (phase == "blocked" and s.goals.reason == PENDING and s.goals.pending_replace is None):
            # A recovered session has no execution authority. Only retire its
            # historical rows after all owners have supplied durable proof.
            if (any(r.status in UNCERTAIN for r in s._rows)
                    and all(r.status in TERMINAL_STATUSES and not r.held_resources and
                            (r.status not in UNCERTAIN or r.command_id in s._proven_uncertain)
                            for r in s._rows)):
                self.pending = Incident(goal, s.goals.gate_epoch, (), (), retiring=True)
                s._queue_stop()
            return True
        if phase != "active" or goal is None or s.mode != "execute" or s.actions.control_mode != "decision":
            return False
        failed = [(r, c) for r, c in s._current_rows(goal)
                  if r.status in FAULTS and r.command_id not in self.handled]
        if not failed:
            return False
        failed_ids = {row.command_id for row, _ in failed}
        self.handled.update(failed_ids)
        for batch in s._batches:
            if not batch["rolled_back"] and failed_ids.intersection(batch["commands"]):
                batch["rolled_back"] = True
                s._record(None, "partial_execution", "partial_owner_rejection", commands=batch["commands"])
        s.goals.block(PENDING)
        self.pending = Incident(goal, s.goals.gate_epoch, tuple(c for _, c in failed), _versions(s),
                                not_before=_observation_deadline(failed))
        s._queue_stop()
        self.describe(self.pending, "checking", False)
        return True

    def describe(self, incident, outcome, stopped):
        s, goal = self.service, incident.goal
        rows = sorted(s._current_rows(goal), key=lambda pair: pair[0].event_seq)
        failed = [(r, c) for r, c in rows if r.status in FAULTS]
        row, cmd = failed[-1]
        self.last = {"goal_id": cmd["goal_id"], "goal_revision": goal.revision,
                     "step_id": goal.payload()["step_id"], "command_id": row.command_id,
                     "action_id": cmd["action_id"], "status": row.status,
                     "reason_code": row.reason_code[:96], "outcome": outcome,
                     "retry_count": max(0, sum(c["action_id"] == cmd["action_id"] for _, c in rows) - 1),
                     "stop_confirmed": stopped,
                     "completed_actions": sorted({c["action_id"] for r, c in rows if r.status == Status.SUCCEEDED})[:8],
                     "robot_state": {}}
        pipeline = s._pipeline_for(goal)
        if pipeline is not None and pipeline.owns(goal) and pipeline.steps:
            step = pipeline.steps[-1]
            if "action_index" in step:
                # An upper segment may contain several separately bound goals.
                # Give the planner the successful prefix inside that segment too.
                self.last["action_index"] = step["action_index"]
                self.last["action_count"] = step["action_count"]
                self.last["completed_substeps"] = [
                    {"index": prev["action_index"], "action_id": prev["binding"]["action_id"]}
                    for prev in pipeline.steps[:-1] if prev["segment_id"] == step["segment_id"]
                    and prev.get("state") == "succeeded" and "completed_ns" in prev
                ][:16]
            step["action_recovery"] = copy.deepcopy(self.last)
        s._record(None, "action_recovery", outcome, command_id=row.command_id,
                  retry_count=self.last["retry_count"])

    def waiting(self, incident):
        if (self.current(incident) and not incident.retiring and self.last["outcome"] == "checking"
                and time.monotonic() >= incident.not_before):
            self.describe(incident, "waiting_for_stop", False)
            self.start_report(incident.goal)

    def review(self, incident, operation_id):
        """One decision point for continuation, exact step retry and replanning."""
        s = self.service
        dispatcher = s.actions.dispatcher
        with s._condition:
            if not self.current(incident) or not s._stop_is_current(operation_id, incident.epoch):
                return
            if time.monotonic() < incident.not_before:
                # Keep the control loop responsive to operator stops. Recheck
                # the ordered proof when the observation period has elapsed.
                s._stop_pending = True
                s._stop_request_retry = False
                s._next_stop_time = incident.not_before
                s._update_stop("requested")
                return
            proof_epoch = s.actions._stop_proof_epoch
        # Authority reads stay outside service locks. The dispatcher checks the
        # epoch again at commit and refuses independent faults.
        try:
            dispatcher.review_stops(automatic_epoch=proof_epoch).result(s._io_timeout)
            s._poll_rows()
        except Exception as exc:
            with s._condition:
                if self.current(incident):
                    s._update_stop("failed", "action_recovery_fenced:" + type(exc).__name__)
                    self.waiting(incident)
            return
        goal = incident.goal
        with s._condition, s.goals._lock:
            if not self.current(incident) or not s._stop_is_current(operation_id, incident.epoch):
                return
            if incident.retiring:
                with dispatcher._lock:
                    if (proof_epoch != dispatcher._epoch or dispatcher._gate or dispatcher.blocked
                            or not s.goals.finish_action_recovery(incident.epoch, goal, "retire")):
                        s._update_stop("failed", "action_recovery_fenced:stop_changed")
                        return
                    self.pending = self.notice = None
                    s._update_stop("proven")
                    terminal = s.goals._terminal_stop
                if incident.commands:
                    self.describe(incident, "retired", True)
            else:
                terminal = None
        if incident.retiring:
            if terminal is not None:
                s._finish_proven_terminal(terminal)
            return
        with s._condition, s.goals._lock:
            if not self.current(incident) or not s._stop_is_current(operation_id, incident.epoch):
                return
            current = s._current_rows(goal)
            required = set(goal.payload()["completion"].get("required_success_actions", []))
            done = {cmd["action_id"] for row, cmd in current if row.status == Status.SUCCEEDED and row.event_seq > 0}
            remaining = [cmd for cmd in incident.commands if cmd["action_id"] not in done]
            valid = (s.mode == "execute" and s.actions.control_mode == "decision"
                     and s.actions._runtime_state in {"ready", "running"}
                     and s._clock() < goal.expires_ns and incident.versions == _versions(s)
                     and getattr(s.backend, "execution_allowed", False) is True)
            outcome = "replan"
            if valid and required and required <= done:
                outcome = "continue"
            elif valid and len(remaining) == 1:
                retry = remaining[0]
                count = sum(c["action_id"] == retry["action_id"] for _, c in current)
                if count <= RETRY_LIMIT:
                    outcome = "retry"
            with dispatcher._lock:
                if (proof_epoch != dispatcher._epoch or dispatcher._gate or dispatcher.blocked
                        or not s.goals.finish_action_recovery(incident.epoch, goal, outcome)):
                    s._update_stop("failed", "action_recovery_fenced:stop_changed")
                    self.waiting(incident)
                    return
                self.pending = self.notice = None
                s._update_stop("proven")
                terminal = s.goals._terminal_stop
                if outcome == "retry":
                    dispatcher.set_gate(True)
            self.describe(incident, outcome, True)
        if outcome == "continue":
            s._finish_proven_completion(goal, incident.epoch)
        elif outcome == "replan":
            s._finish_proven_terminal(terminal)
        else:
            # Use the very same guarded admission path, with a fresh snapshot and
            # command ID. Never refresh a lease, mutate params or rerun a prefix.
            try:
                snapshot = s.build_snapshot()
                if snapshot is None or snapshot.goal["goal_id"] != goal.payload()["goal_id"]:
                    raise RuntimeError("recovery_superseded")
                s._apply(snapshot, None, retry=retry)
            except Exception:
                with s._condition:
                    if (s.goals.active != goal or s.goals.gate_epoch != incident.epoch
                            or s.goals.phase != "active" or s._closed):
                        return
                    self.describe(incident, "replan", True)
                    s.goals.stop("action_replan_required", terminal_status="failed")
                    s._queue_stop()
