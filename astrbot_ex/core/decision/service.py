"""Fail-closed B04 coordinator. Backend and persistence never run under runtime locks."""
from __future__ import annotations

import copy
import json
import queue
import threading
import time
import uuid
from collections import deque
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass

from ..actions.dispatcher import DispatcherBusy
from ..actions.ledger import LedgerBusy, LedgerClosed, LedgerFault, OwnerBinding
from ..actions.models import ActionCommand, ActionStatus, ContractError, TERMINAL_STATUSES, measure_json_budget, validate_params
from .action_prompts import ExpiredBindingFeedback
from .action_recovery import ActionRecovery, PENDING, UNCERTAIN
from .backends import MockBackend
from .primitive_pipeline import PrimitivePipeline
from .goal_manager import GoalManager
from .instruction_input import InstructionInputError
from .models import BackendDecision, DecisionSnapshot, VersionSet, validate_backend_selection
from .observations import ObservationStore


class ShutdownErrors(RuntimeError):
    """Python 3.10-compatible aggregate retaining every original exception."""

    def __init__(self, message: str, exceptions) -> None:
        self.exceptions = tuple(exceptions)
        super().__init__(message + f" ({len(self.exceptions)} errors)")


class _ApplicationIOError(RuntimeError):
    """Application refresh failed, independently of backend choice validation."""


@dataclass(frozen=True)
class _FeedbackWait:
    pipeline: PrimitivePipeline
    snapshot: DecisionSnapshot
    error: ExpiredBindingFeedback
    deadline_ns: int

    def ready(self, observations, now_ns):
        if now_ns >= self.deadline_ns:
            self.error.details["refresh_result"] = "deadline"
            raise self.error
        return self.error.newer(observations)


class DecisionService:
    def __init__(self, action_service, *, backend=None, topic_bus=None,
                 environment=None, max_hz: float = 5, backend_timeout: float = 2,
                 max_snapshot_age_ms: int = 2000, io_timeout: float = 1,
                 observation_timeout: float | None = None, admission_timeout: float | None = None,
                 clock_ns=time.monotonic_ns) -> None:
        self._observation_timeout = io_timeout if observation_timeout is None else observation_timeout
        self._admission_timeout = self._observation_timeout if admission_timeout is None else admission_timeout
        if not (0 < self._admission_timeout < float("inf")):
            raise ValueError("positive finite admission timeout required")
        if max_hz <= 0 or backend_timeout <= 0 or io_timeout <= 0:
            raise ValueError("positive decision timing limits required")
        self.actions = action_service
        self.catalog = action_service.catalog
        self.backend = backend or MockBackend()
        self._bound_step = None
        self._backend_name = type(self.backend).__name__
        self._backend_switch = None
        self._backend_cleanup_error = ""
        self._backend_applying = False
        self.environment = environment
        self._environment_snapshot = environment.snapshot() if environment is not None else None
        self._clock = clock_ns
        self._interval_ns = int(1e9 / max_hz)
        self._timeout_ns = int(backend_timeout * 1e9)
        self._max_age_ms, self._io_timeout = max_snapshot_age_ms, io_timeout
        self._lock = threading.RLock()
        self._condition = threading.Condition(self._lock)
        self._closed = False
        self.mode = "disabled"
        self.config_revision = 0
        self.goals = GoalManager(self.catalog, revoke=self._revoke_goal, clock_ns=clock_ns)
        if self.actions.dispatcher.blocked:
            self.goals.block("startup_fault" if self.actions.dispatcher._independent_fault else PENDING)
        self.observations = ObservationStore(topic_bus, clock_ns=clock_ns, on_update=self.notify)
        self._dirty = False
        self._stop_pending = False
        self._stop_dispatcher_epoch = -1
        self._stop_attempt_epoch = -1
        self._stop_attempts = 0
        self._next_stop_time = 0.0
        self._stop_error = ""
        self._stop_operation = None
        self._stop_request_retry = False
        self._review_future = None
        self._backend_input = None
        self._backend_result = None
        # Upper-step input rounds share the single backend thread with decide().
        # They never touch Goal state, the dispatcher or ActionService.
        self._instruction_input = None
        self._instruction_running = None
        self._instruction_result = None
        self._instruction_rounds = 0
        self._last_instruction = None
        self._structured_primitives = None
        self._text_primitives = None
        self._task_primitive = None
        self._batch_history = {}
        self._primitive_owner = None
        self._primitive_reason = "primitive_provider_unavailable"
        self._primitive_request = None
        self._primitive_running = None
        self._live_snapshot = None
        self._timed_out = False
        self._next_request_ns = 0
        self._failures = 0
        self._rows = ()
        self._proven_uncertain = set()
        self._last_catalog_revision = -1
        self._feedback_wait: _FeedbackWait | None = None
        self._last_framework_versions = None
        self._last_error = ""
        self._decisions = deque(maxlen=128)
        self._last_snapshot = None
        self._management_trace = None
        self._management_trace_dropped = 0
        self._dispatch_snapshot = None
        self._batches = deque(maxlen=64)
        self._last_poll_ns = 0
        self._last_stop_epoch = -1
        self.completion_hook = None
        self.recovery = ActionRecovery(self)
        self._decision_rejection = None
        self._control = threading.Thread(target=self._run, name="decision-control", daemon=True)
        self._backend_worker = threading.Thread(target=self._backend_loop, name="decision-backend", daemon=True)
        self._backend_worker.start()
        self._control.start()

    def _revoke_goal(self) -> None:
        if getattr(self, "completion_hook", None) is not None and self.actions.control_mode == "decision":
            self.actions.revoke_decision()
        else:
            self.actions.revoke()  # independent B04/SDK retains generic safety behavior

    def notify(self) -> None:
        with self._condition:
            self._dirty = True  # a single coalescing bit, never one future per frame
            snapshot = self._dispatch_snapshot or self._last_snapshot
            if snapshot and self.mode == "execute" and any(
                    "target" in params or "target_ref" in params for params in snapshot.goal["parameters"].values()):
                # Invalidate target-bound queued starts before their Actor guard.
                entries = {e["owner"]: e for e in self.catalog.snapshot().entries}
                for owner in snapshot.owners:
                    entry = entries.get(owner["owner"])
                    if entry is None:
                        continue
                    for candidate in owner["candidates"]:
                        if candidate["kind"] != "start":
                            continue
                        aid = candidate["action_id"]
                        params = snapshot.goal["parameters"][aid]
                        if "target" not in params and "target_ref" not in params:
                            continue
                        action = next(a for a in entry["manifest"]["actions"] if a["action_id"] == aid)
                        _, reason = self.observations.relevant(action, params, dangerous=action["danger"] == "high")
                        if reason:
                            self.request_stop(reason)
                            break
            self._condition.notify_all()

    def start_bound_step(self, step, raw):
        """Admit one already-bound step on the regular decision worker."""
        with self._condition:
            goal, _, phase = self.goals.current()
            if (goal is not None or self.goals.pending_replace is not None or phase == "blocked"
                    or self.mode != "execute" or self.actions.control_mode != "decision"
                    or self.primitives is not None and self.primitives.active):
                raise ValueError("decision_busy_or_disabled")
            self._check_backend_switch()
            step.validate_binding(step.binding)
            receipt = self.goals.submit(dict(raw, expected_revision=self.goals.revision))
            self._bound_step = step
            self._queue_stop()
            self._dirty = True
            self._condition.notify_all()
            return receipt

    def _pipeline_for(self, goal):
        plan = self._task_primitive
        if plan is not None and goal is not None and plan.goal_revision == goal.revision and plan.owns(goal):
            return plan
        if self._bound_step is not None and self._bound_step.owns(goal):
            return self._bound_step
        return self.primitives

    def submit_goal(self, raw) -> dict:
        return self._submit_goal(raw)

    def prepare_task_primitive(self, raw):
        with self._condition:
            if not getattr(self.backend, "primitive_only", False):
                return None
            epoch, source = self.config_revision, self._text_primitives
            if source is None:
                raise ValueError("task_binding_unavailable")
        binding = source.provider.bind_task(raw)
        if source.provider.execution_params(binding) != raw["parameters"][binding["action_id"]]:
            raise ValueError("task_binding_changed")
        plan = PrimitivePipeline(self, source.provider, None, text_input=True)
        plan.binding, plan.epoch, plan.phase = binding, epoch, "running"
        plan.goal_id = raw["goal_id"]
        plan.owned_goals.add(plan.goal_id)
        plan.steps = [{"segment_id":raw["step_id"], "goal_id":plan.goal_id}]
        return plan

    def _submit_goal(self, raw, *, pipeline=None, task_primitive=None) -> dict:
        with self._condition:
            if self._closed:
                raise RuntimeError("decision service closed")
            self._check_backend_switch()
            goal_id = raw.get('goal_id') if isinstance(raw, dict) else raw.goal_id
            if pipeline is None:
                if task_primitive is not None and (task_primitive.epoch != self.config_revision
                        or self._text_primitives is None or task_primitive.provider is not self._text_primitives.provider
                        or self._instruction_busy_locked() or self._primitive_running is not None):
                    raise ValueError("task_binding_unavailable")
                if getattr(self.backend, "primitive_only", False) and task_primitive is None:
                    raise ValueError("bound_primitive_required")
                if self.primitives is not None and goal_id in self.primitives.owned_goals:
                    raise ValueError("primitive_goal_id_reserved")
            elif (pipeline is not self.primitives or pipeline.phase != "submitting"
                    or pipeline.goal_id != goal_id):
                raise RuntimeError("primitive_dispatch_changed")
            result = self.goals.submit(raw)
            if task_primitive is not None:
                task_primitive.goal_revision = result["revision"]
                self._task_primitive = task_primitive
            if self.primitives is not None and pipeline is None:
                self.primitives.cancel("superseded_by_goal")
            if self.goals.status()["phase"] in {"pending_cancel", "blocked"}:
                self._queue_stop()
            self._dirty = True
            self._condition.notify_all()
            return result

    def cancel_goal(self, raw) -> dict:
        with self._condition:
            if self._closed:
                raise RuntimeError("decision service closed")
            epoch = self.goals.gate_epoch
            result = self.goals.cancel(raw)
            if self.primitives is not None:
                self.primitives.cancel('goal_canceled')
            if self.goals.gate_epoch != epoch:
                self._queue_stop()
                self._condition.notify_all()
            return result

    def renew_goal(self, raw) -> dict:
        result = self.goals.renew(raw)
        self.notify()
        return result

    def set_mode(self, mode: str) -> None:
        if mode not in {"disabled", "shadow", "execute"}:
            raise ValueError("decision mode must be disabled, shadow or execute")
        with self._condition:
            if self._closed:
                raise RuntimeError("decision service closed")
            self._check_backend_switch()
            if mode == "execute" and getattr(self.backend, "execution_allowed", False) is not True:
                raise RuntimeError("backend_execute_not_allowed")
            if mode != self.mode:
                self.request_stop("decision_mode_changed")
                self.mode = mode
                self.config_revision += 1
                self._dirty = True
                self._condition.notify_all()

    def configuration_changed(self) -> None:
        with self._condition:
            self._check_backend_switch()
            self.config_revision += 1
            self.request_stop("config_revision_changed")

    def reconfigure_backend(self, config) -> None:
        """Trusted configuration entry: EX revision invalidates results before backend epoch."""
        with self._condition:
            if self._closed:
                raise RuntimeError("decision service closed")
            self._check_backend_switch()
            reconfigure = getattr(self.backend, "reconfigure", None)
            if not callable(reconfigure):
                raise ValueError("backend does not support configuration")
            self.config_revision += 1
            self.request_stop("config_revision_changed")
            reconfigure(config)

    def _check_backend_switch(self) -> None:
        if self._backend_switch is not None:
            raise RuntimeError("backend_switch_in_progress")

    def _queue_stop(self, *, new_request: bool = False) -> None:
        """Under the state lock. Retries retain one operation, not one per poll."""
        epoch = self.goals.gate_epoch
        self.recovery.stop_requested()
        if (new_request or self._stop_operation is None or
                self._stop_operation["gate_epoch"] != epoch):
            with self.actions.dispatcher._lock:
                self._stop_dispatcher_epoch = getattr(self.actions.dispatcher, "_epoch", -1)
            self._stop_operation = {"operation_id": uuid.uuid4().hex,
                "ex_session": self.goals.ex_session, "gate_epoch": epoch,
                "state": "requested", "reason": self.goals.reason,
                "attempts": 0, "error": ""}
            self._stop_error = ""
            self._stop_attempt_epoch = epoch
            self._stop_attempts = 0
            self._next_stop_time = 0.0
            self._stop_request_retry = False
        self._stop_pending = True
        self._condition.notify_all()

    def _stop_is_current(self, operation_id, epoch) -> bool:
        return (self._stop_operation is not None and
                self._stop_operation["operation_id"] == operation_id and
                self.goals.gate_epoch == epoch)

    def _update_stop(self, state, error="") -> None:
        self._stop_error = error[:256]
        self._stop_operation.update(state=state, error=self._stop_error,
                                    attempts=self._stop_attempts,
                                    gate_epoch=self.goals.gate_epoch)

    def request_stop(self, reason: str = "decision_stop") -> dict:
        """Return a request receipt. Only status()['stop'].state='proven' proves completion."""
        with self._condition:
            if self._closed:
                raise RuntimeError("decision service closed")
            if self.primitives is not None:
                self.primitives.cancel(reason)
            self.goals.stop(reason)  # closes Dispatcher gate immediately
            self._queue_stop(new_request=True)
            return copy.deepcopy(self._stop_operation)

    def configure_management_trace(self, trace_queue) -> None:
        """Trusted, optional nonblocking queue. No I/O or callback under control locks."""
        if trace_queue is not None and not isinstance(trace_queue, queue.Queue):
            raise ValueError("invalid_management_trace_queue")
        with self._lock:
            self._management_trace = trace_queue

    def _trace(self, kind, frozen=None, **data) -> None:
        sink = self._management_trace
        if sink is None:
            return
        event = {"kind": kind, "time_ns": time.monotonic_ns(),
                 "snapshot_id": frozen.snapshot_id if frozen is not None else None, **data}
        try:
            sink.put_nowait(event)
        except queue.Full:
            self._management_trace_dropped += 1

    def management_stop(self, reason="management_stop") -> dict:
        """Disable and revoke atomically; return the receipt for this final stop intent."""
        with self._condition:
            if self._closed:
                raise RuntimeError("decision_service_closed")
            if self.mode != "disabled":
                self.mode = "disabled"
                self.config_revision += 1
            receipt = self.request_stop(reason)
            self._dirty = True
            return receipt

    def cancel_backend_wait(self, operation_id) -> dict:
        """Cancel local waiting only after a matching stop request closed the gate."""
        with self._lock:
            if (self._stop_operation is None or self._stop_operation["operation_id"] != operation_id
                    or self._closed):
                raise RuntimeError("stop_operation_superseded")
            backend = self.backend
        cancel = getattr(backend, "cancel", None)
        if callable(cancel):
            cancel()
        return {"cancel_requested": callable(cancel), "remote_stop_proven": False}

    def management_idle_check(self) -> None:
        """Trusted preflight for configuration only; no backend construction or mode change."""
        with self._lock:
            versions = self._backend_idle()
        self._check_stopped_actions()
        with self._lock:
            if self._backend_idle() != versions:
                raise RuntimeError("management_context_changed")

    def management_set_mode(self, mode, *, gate_epoch, config_revision) -> None:
        """Apply a mode only at the captured intent boundary; a newer stop wins."""
        with self._condition:
            if self.goals.gate_epoch != gate_epoch or self.config_revision != config_revision:
                raise RuntimeError("management_context_changed")
            self.set_mode(mode)

    def management_review(self, operation_id):
        with self._condition:
            if self._stop_operation is None or self._stop_operation["operation_id"] != operation_id:
                raise RuntimeError("stop_operation_superseded")
            return self.review()

    def backend_requests_idle(self) -> bool:
        with self._lock:
            return (self.recovery.job is None and not self.recovery.reporting
                    and self._live_snapshot is None and self._backend_input is None and
                    self._backend_result is None and not self._backend_applying and
                    self._primitive_running is None and self._primitive_request is None and
                    (self._instruction_running is None or self._instruction_running[4] is None) and
                    (self._instruction_input is None or self._instruction_input[4] is None))

    def _backend_idle(self) -> tuple[int, int, int]:
        """Under the state lock; called again at the atomic replacement boundary."""
        if self._closed:
            raise RuntimeError("decision_service_closed")
        if self.mode != "disabled":
            raise RuntimeError("backend_switch_requires_disabled")
        goal, epoch, phase = self.goals.current()
        if goal is not None or self.goals.pending_replace is not None or phase != "idle":
            raise RuntimeError("backend_switch_goal_not_idle")
        if (self._stop_pending or self._review_future is not None or
                self._stop_operation is not None and self._stop_operation["state"] != "proven"):
            raise RuntimeError("backend_switch_stop_in_progress")
        if not self.backend_requests_idle():
            raise RuntimeError("backend_switch_request_in_progress")
        with self.actions.dispatcher._lock:
            dispatcher = self.actions.dispatcher
            if dispatcher._gate or dispatcher.blocked or dispatcher._pending or any(
                    live.status not in TERMINAL_STATUSES for live in dispatcher._live.values()):
                raise RuntimeError("backend_switch_actions_not_idle")
            return self.config_revision, epoch, dispatcher._epoch

    def _check_stopped_actions(self) -> None:
        """Read fresh durable facts outside the state lock, within one I/O budget."""
        deadline = time.monotonic() + self._io_timeout
        def read(future):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError("backend_switch_ledger_timeout")
            result = future.result(remaining)
            if time.monotonic() >= deadline:
                raise RuntimeError("backend_switch_ledger_timeout")
            return result
        cursor = ""
        for _ in range(20):
            page = read(self.actions.ledger.list_commands(after_id=cursor, limit=500))
            for row in page:
                if row.status not in TERMINAL_STATUSES or row.held_resources:
                    raise RuntimeError("backend_switch_actions_not_stopped")
                if row.status not in {ActionStatus.SUCCEEDED, ActionStatus.REJECTED}:
                    proof = read(self.actions.ledger.stop_proof(
                        row.command_id, OwnerBinding(row.owner, row.generation)))
                    if proof is None or proof.stopped is not True:
                        raise RuntimeError("backend_switch_stop_not_proven")
            if len(page) < 500:
                return
            cursor = page[-1].command_id
        raise RuntimeError("backend_switch_ledger_capacity")

    def replace_backend(self, name: str, factory, *, expected_gate_epoch=None, expected_config_revision=None) -> dict:
        """Trusted framework factory only, never a callable/import path from a wire request.

        Construct outside locks. Commit identity and revision together. Retired
        cleanup failure is reported with applied=True; it never rolls back to a
        backend whose close() may already have destroyed its resources.
        """
        if not isinstance(name, str) or not name.strip() or len(name) > 128 or not callable(factory):
            raise ValueError("invalid_backend_replacement")
        with self._condition:
            self._check_backend_switch()
            versions = self._backend_idle()
            if ((expected_gate_epoch is not None and versions[1] != expected_gate_epoch) or
                    (expected_config_revision is not None and versions[0] != expected_config_revision)):
                raise RuntimeError("backend_switch_superseded")
            token = self._backend_switch = uuid.uuid4().hex
            previous = self.backend
        candidate, applied = None, False
        try:
            self._check_stopped_actions()
            candidate = factory()
            if (candidate is previous or not callable(getattr(candidate, "decide", None)) or
                    not callable(getattr(candidate, "close", None))):
                raise ValueError("invalid_backend_interface")
            self._check_stopped_actions()
            with self._condition, self.actions.dispatcher._lock:
                if self._backend_switch != token or self._backend_idle() != versions:
                    raise RuntimeError("backend_switch_superseded")
                self.backend, self._backend_name = candidate, name
                self.config_revision += 1
                self._failures = 0
                self._next_request_ns = 0
                self._backend_cleanup_error = ""
                self.request_stop("backend_changed")
                self._dirty = True
                applied = True
            try:
                previous.close()
            except Exception:
                with self._condition:
                    self._backend_cleanup_error = "retired_backend_close_failed"
            with self._condition:
                return {"applied": True, "backend": self._backend_name,
                        "config_revision": self.config_revision,
                        "cleanup_error": self._backend_cleanup_error,
                        "new_authorization_required": True}
        finally:
            if candidate is not None and candidate is not previous and not applied:
                try:
                    candidate.close()
                except Exception:
                    pass  # Preserve the original construction/conflict failure.
            with self._condition:
                if self._backend_switch == token:
                    self._backend_switch = None
                    self._condition.notify_all()

    def review(self):
        from concurrent.futures import Future
        with self._condition:
            if self._closed:
                raise RuntimeError("decision service closed")
            self._check_backend_switch()
            if self._review_future is not None and not self._review_future.cancelled():
                return self._review_future
            future = self._review_future = Future()
            self._condition.notify_all()
            return future

    def tick(self) -> None:
        # Called under the runtime tick lock: signal only, no DB/backend waits.
        with self._condition:
            self._dirty = True
            self._condition.notify_all()

    def _versions(self, catalog) -> VersionSet:
        state = self.goals.status()
        environment_generation = (self._environment_snapshot["generation"] if self._environment_snapshot is not None
                                  else self.actions._environment_revision)
        with self.actions.dispatcher._lock:
            gate_epoch = self.actions.dispatcher._epoch
        return VersionSet(self.goals.ex_session, state["revision"],
                          self.config_revision + self.actions._config_revision, catalog.revision,
                          environment_generation, gate_epoch,
                          {e["owner"]: e["generation"] for e in catalog.entries})

    def _observe_progress_rows(self) -> None:
        # Admission, stop and pre-dispatch checks still use ordered reads.
        view = self.actions.ledger.committed_progress()
        if view is None:
            self._poll_rows()
        else:
            self._update_rows(*view)

    def _update_rows(self, rows, proven) -> None:
        with self._lock:
            if rows != self._rows:
                self._dirty = True
            self._rows = rows
            self._proven_uncertain = proven

    def _poll_rows(self) -> None:
        # Authority reads remain ordered behind the writer, with one total
        # observation budget independent of admission and physical stop budgets.
        deadline = time.monotonic() + self._observation_timeout
        future = self.actions.ledger.execution_snapshot()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("decision observation read deadline")
        rows, proven = future.result(remaining)
        if time.monotonic() >= deadline:
            raise TimeoutError("decision observation read deadline")
        with self._lock:
            if rows != self._rows:
                self._dirty = True
            self._rows, self._proven_uncertain = rows, proven

    def _current_rows(self, goal):
        result = []
        for row in self._rows:
            command = json.loads(row.canonical_command)["command"]
            if (command["ex_session"] == self.goals.ex_session and
                    command["goal_revision"] == goal.revision and command["goal_id"] == goal.payload()["goal_id"]):
                result.append((row, command))
        return result

    def _hard_start(self, entry, action, params, occupied) -> tuple[list[dict], str]:
        if not entry["available"]:
            return [], entry["unavailable_reason"] or "owner_unavailable"
        if self.mode != "execute" and self.mode != "shadow":
            return [], "decision_disabled"
        if self.actions.control_mode != "decision":
            return [], "legacy_isolation"
        if self.actions._runtime_state not in (action["requires_runtime_state"] or ["running", "ready"]):
            return [], "runtime_state_changed"
        if self.actions.dispatcher.blocked:
            return [], "dispatcher_blocked"
        if validate_params(action["schema"], params):
            return [], "parameter_schema_invalid"
        if any(row.status not in TERMINAL_STATUSES for row in self._rows):
            return [], "live_round_requires_stable_dispatch_context"
        if set(action["resources"]) & occupied:
            return [], "resource_busy"
        if self._environment_snapshot is not None:
            env = self._environment_snapshot
            if env["phase"] != "idle":
                return [], "environment_transition"
        return self.observations.relevant(action, params, dangerous=action["danger"] == "high")

    def build_snapshot(self) -> DecisionSnapshot | None:
        with self._lock:
            goal, _, phase = self.goals.current()
            if goal is None or phase != "active" or self._clock() >= goal.expires_ns or self.mode == "disabled":
                return None
            catalog = self.catalog.snapshot()
            payload = goal.payload()
            rows = self._current_rows(goal)
            occupied = {r for row in self._rows for r in row.held_resources}
            owners, observed = [], {}
            counter = 0
            snapshot_id = uuid.uuid4().hex
            for entry in catalog.entries:
                allowed = [a for a in entry["manifest"]["actions"] if a["action_id"] in payload["allowed_actions"]]
                own = [(r, c) for r, c in rows if r.owner == entry["owner"] and r.status not in TERMINAL_STATUSES]
                if not allowed and not own:
                    continue
                candidates = []
                def option(kind, description, **kw):
                    nonlocal counter
                    counter += 1
                    candidates.append({"option_id": f"{snapshot_id}:{counter}", "kind": kind,
                                       "description": description, "eligible": True, **kw})
                option("wait", "Wait without dispatch or extending an action lease.")
                option("request_replan", "Ask AEB to supply new goal parameters; never choose another goal.")
                for row, command in own[:1]:
                    option("keep", "Keep this existing command; do not replay start.",
                           command_id=row.command_id, action_id=command["action_id"])
                    option("cancel", "Request bounded cancellation and committed stop evidence.",
                           command_id=row.command_id, action_id=command["action_id"])
                if not own:
                    for action in allowed:
                        if any(c["action_id"] == action["action_id"] and r.status == ActionStatus.SUCCEEDED for r, c in rows):
                            continue
                        observations, reason = self._hard_start(entry, action, payload["parameters"][action["action_id"]], occupied)
                        for item in observations:
                            observed[item["source_id"]] = item
                        if not reason:
                            option("start", action["description"], action_id=action["action_id"])
                        else:
                            candidates[1]["reason_code"] = reason
                owners.append({"owner": entry["owner"], "plugin_generation": entry["generation"],
                               "status": entry["state"], "candidates": candidates})
            snapshot = DecisionSnapshot.parse({"schema_version": 1, "snapshot_id": snapshot_id,
                "created_monotonic_ns": self._clock(), "versions": self._versions(catalog).to_dict(),
                "goal": {key: payload[key] for key in ("task_id", "goal_id", "goal_text_en", "allowed_actions", "parameters")},
                "observations": list(observed.values()), "owners": owners})
            self._last_snapshot = snapshot
            return snapshot

    def _record(self, snapshot, outcome, reason="", **details) -> None:
        with self._lock:
            self._decisions.append({"snapshot_id": snapshot.snapshot_id if snapshot else None,
                                    "outcome": outcome, "reason_code": reason[:256], **details})
            self._last_error = reason[:256]
            if snapshot is not None:
                self._trace("outcome", snapshot, outcome=outcome, reason_code=reason[:256], details=details)

    def _validate_response(self, snapshot, decision, *, retry=None):
        current = self._versions(self.catalog.snapshot())
        current_values = current.to_dict()
        for key, value in snapshot.versions.to_dict().items():
            if current_values[key] != value:
                raise RuntimeError(f"{key}_changed")
        goal, _, phase = self.goals.current()
        if goal is None or phase != "active" or self._clock() >= goal.expires_ns:
            raise RuntimeError("goal_authorization_expired")
        age = (self._clock() - snapshot.created_monotonic_ns) / 1e6
        if age < 0 or age > self._max_age_ms:
            raise RuntimeError("snapshot_age_expired")
        live_observations = {o["source_id"]: o for o in self.observations.snapshot(
            o["source_id"] for o in snapshot.observations)}
        expired = None
        for old in snapshot.observations:
            live = live_observations.get(old["source_id"])
            if live is None:
                raise RuntimeError("observation_missing")
            if live["source_epoch"] != old["source_epoch"]:
                raise RuntimeError("observation_source_epoch_changed")
            if live["description_hash"] != old["description_hash"]:
                raise RuntimeError("observation_description_changed")
            # A bound action may defer for one expired source only. Check every
            # other source before deferring and keep model request data frozen.
            if live["health"]["status"] != "ok":
                if decision is not None or live["health"]["status"] != "stale":
                    raise RuntimeError(live["health"]["reason_code"])
            if decision is None:
                if old["health"]["status"] == "error":
                    raise RuntimeError(old["health"]["reason_code"])
                candidate = live if live["health"]["status"] == "stale" else old
                if candidate["health"]["status"] == "stale":
                    if expired is not None:
                        raise RuntimeError("observation_expired")
                    expired = candidate
        if expired is not None:
            raise ExpiredBindingFeedback("observation_expired", expired)
        self.observations.request_observations(snapshot.observations)
        if decision is None:
            # A bound primitive already names its single allowed action and exact parameters.
            # Keep the same admission, observation, revision and dispatcher checks as model selections.
            pipeline = self._pipeline_for(goal)
            if retry is not None:
                if (retry["ex_session"] != self.goals.ex_session or retry["goal_revision"] != goal.revision
                        or retry["goal_id"] != snapshot.goal["goal_id"]
                        or retry["params"] != snapshot.goal["parameters"].get(retry["action_id"])
                        or retry["command_id"] not in self.recovery.handled):
                    raise RuntimeError("recovery_authorization_changed")
                selected = [opt for owner in snapshot.owners if owner["owner"] == retry["owner"]
                            and owner["plugin_generation"] == retry["plugin_generation"]
                            for opt in owner["candidates"] if opt["kind"] == "start"
                            and opt["eligible"] and opt.get("action_id") == retry["action_id"]]
                if len(selected) != 1:
                    raise RuntimeError("recovery_action_unavailable")
                if pipeline is None or not pipeline.owns(goal):
                    return selected
                if pipeline.binding["action_id"] != retry["action_id"]:
                    raise RuntimeError("recovery_binding_changed")
            if (pipeline is None or not pipeline.owns(goal) or pipeline.phase != "running"
                    or pipeline.goal_id != snapshot.goal["goal_id"] or (retry is None and self._current_rows(goal))):
                raise RuntimeError("primitive_dispatch_changed")
            # This check also runs under the observation lock just before admission.
            wait = self._feedback_wait
            if wait is not None:
                if (wait.pipeline is not pipeline or wait.snapshot.goal != snapshot.goal
                        or not wait.ready(self.observations, self._clock())):
                    raise RuntimeError("bound_feedback_changed")
                for original in wait.snapshot.observations:
                    live = live_observations.get(original["source_id"])
                    if live is None or live["source_epoch"] != original["source_epoch"]:
                        raise RuntimeError("observation_source_epoch_changed")
                    if live["description_hash"] != original["description_hash"]:
                        raise RuntimeError("observation_description_changed")
            if pipeline.text_input:
                pipeline.provider.validate_binding(pipeline.binding)
                if pipeline is self._task_primitive or pipeline is self._text_primitives:
                    expected = snapshot.goal["parameters"][pipeline.binding["action_id"]]
                    if pipeline.provider.execution_params(pipeline.binding) != expected:
                        raise RuntimeError("task_binding_changed")
            candidates = [option for owner in snapshot.owners for option in owner["candidates"]
                          if option["kind"] == "start" and option["eligible"]
                          and option["action_id"] == pipeline.binding["action_id"]]
            if (len(snapshot.owners) != 1 or len(candidates) != 1
                    or snapshot.owners[0]["owner"] != pipeline.bound_owner):
                raise RuntimeError("bound_action_unavailable")
            return candidates
        return validate_backend_selection(snapshot, decision, current)

    def _reject_decision(self, snapshot, decision, reason) -> None:
        """Preserve the choice, revoke this Goal, then use the proven terminal path."""
        with self.goals._lock, self.actions.dispatcher._lock:
            # Fence the original snapshot at revocation, not only at reply parsing.
            self._validate_response(snapshot, decision)
            terminal = self.goals.reject_decision(snapshot.versions.goal_revision, reason,
                goal_id=snapshot.goal["goal_id"])
            if terminal is None:
                raise RuntimeError("goal_authorization_expired")
        diagnostic = {"snapshot_id": snapshot.snapshot_id, "backend": decision.backend,
            "model": decision.model, "choices": copy.deepcopy(decision.choices),
            "choice_count": len(decision.choices), "truncated": False}
        # Journal facts have an 8 KiB budget. Keep original scores, never normalize
        # or substitute options; the local decision record retains the full reply.
        while len(json.dumps(diagnostic, ensure_ascii=False).encode("utf-8")) > 3500:
            diagnostic["truncated"] = True
            choice = diagnostic["choices"][-1]
            probabilities = choice.get("probabilities", {})
            if probabilities:
                choice.setdefault("probability_count", len(probabilities))
                probabilities.pop(next(reversed(probabilities)))
            else:
                diagnostic["choices"].pop()
        self._decision_rejection = (terminal, diagnostic)
        self._queue_stop()
        self._record(snapshot, "decision_rejected", reason, decision=decision.to_dict())

    def _defer_bound_feedback(self, snapshot, pipeline, error) -> bool:
        """Wait once before submission. Never rebind a pinned target or a model reply."""
        with self._condition:
            goal, _, phase = self.goals.current()
            if (self._closed or self._stop_pending or phase != "active" or goal is None
                    or self._pipeline_for(goal) is not pipeline or not pipeline.owns(goal)
                    or pipeline.phase != "running" or goal.revision != snapshot.versions.goal_revision
                    or goal.payload()["goal_id"] != snapshot.goal["goal_id"]
                    or self._current_rows(goal) or pipeline.steps[-1].get("action_submit_ns") is not None
                    or any("target" in p or "target_ref" in p for p in snapshot.goal["parameters"].values())):
                return False
            # Only a short gap qualifies (at most one additional source TTL).
            # The replacement must independently satisfy the original TTL.
            with self.observations._lock:
                spec = self.observations._specs.get(error.source)
                if (not spec or not spec["enabled"] or spec["description_hash"] != error.description
                        or not spec["max_age_ms"] < error.age_ms <= 2 * spec["max_age_ms"]):
                    return False
            # Keep the original authority, never extend an existing goal lease.
            deadline = min(goal.expires_ns, self._clock() + 150_000_000)
            self._feedback_wait = _FeedbackWait(pipeline, snapshot, error.with_traceback(None), deadline)
            self._record(snapshot, "feedback_wait", source_id=error.source, seq=error.seq)
            return True

    def _reject_bound_dispatch(self, snapshot, pipeline, error) -> bool:
        """Retire an unsent bound action through the proven durable failure path."""
        with self._condition, self.goals._lock, self.actions.dispatcher._lock:
            goal, _, phase = self.goals.current()
            if (phase != "active" or goal is None or not pipeline.active or not pipeline.owns(goal)
                    or goal.revision != snapshot.versions.goal_revision
                    or goal.payload()["goal_id"] != snapshot.goal["goal_id"]
                    or pipeline.steps[-1].get("action_submit_ns") is not None
                    or self._current_rows(goal)):
                return False
            terminal = self.goals.reject_decision(goal.revision, "bound_dispatch_rejected",
                                                 goal_id=snapshot.goal["goal_id"])
            if terminal is None:
                return False
            diagnostic = {"kind": "bound_dispatch", "motion_admitted": False,
                "snapshot_id": snapshot.snapshot_id, "failure_code": str(error)[:128]}
            details = getattr(error, "details", None)
            if isinstance(details, dict) and measure_json_budget(details) is None:
                diagnostic["failure_details"] = copy.deepcopy(details)
            self._decision_rejection = (terminal, diagnostic)
            pipeline.phase, pipeline.reason = "rejected", diagnostic["failure_code"]
            pipeline.steps[-1].update(state="rejected", reason=pipeline.reason)
            self._queue_stop()
            self._record(snapshot, "decision_rejected", "bound_dispatch_rejected", **diagnostic)
            return True

    def _apply(self, snapshot, decision, *, retry=None) -> None:
        try:
            if self.environment is not None:
                self._environment_snapshot = self.environment.snapshot()
            self._poll_rows()
        except Exception as exc:
            raise _ApplicationIOError(str(exc)) from exc
        with self._lock:
            if decision is None:
                # A bound action has no model response tied to the old options.
                # Build its options after ordered I/O, without renewing the goal
                # or accepting a different goal, binding or authority generation.
                fresh = self.build_snapshot()
                if fresh is None:
                    raise RuntimeError("goal_authorization_expired")
                for key, value in snapshot.versions.to_dict().items():
                    if fresh.versions.to_dict()[key] != value:
                        raise RuntimeError(f"{key}_changed")
                if fresh.goal != snapshot.goal:
                    raise RuntimeError("primitive_dispatch_changed")
                snapshot = fresh
            selected = self._validate_response(snapshot, decision, retry=retry)
            catalog = self.catalog.snapshot()
            entries = {e["owner"]: e for e in catalog.entries}
            threshold = getattr(self.backend, "min_confidence", None)
            if (decision is not None and self.mode == "execute" and threshold is not None and any(
                    choice.get("confidence", 0) < threshold for choice in decision.choices)):
                if getattr(self.backend, "execution_allowed", False) is not True:
                    raise RuntimeError("backend_execute_not_allowed")
                self._reject_decision(snapshot, decision, "low_confidence")
                return
            occupied = {r for row in self._rows for r in row.held_resources}
            starts, cancels, observed, replans = [], [], {}, []
            owner_by_option = {c["option_id"]: o["owner"] for o in snapshot.owners for c in o["candidates"]}
            for option in selected:
                owner = owner_by_option[option["option_id"]]
                if option["kind"] == "start":
                    entry = entries[owner]
                    action = next(a for a in entry["manifest"]["actions"] if a["action_id"] == option["action_id"])
                    observations, reason = self._hard_start(entry, action, snapshot.goal["parameters"][action["action_id"]], occupied)
                    if reason:
                        raise RuntimeError(reason)
                    occupied.update(action["resources"])  # reserve the whole round before any dispatch
                    starts.append((entry, action))
                    bound = {item["source_id"]: item for item in snapshot.observations}
                    for source in action["requires_observations"]:
                        if source not in bound:
                            raise RuntimeError("request_observation_missing")
                        observed[source] = bound[source]
                elif option["kind"] == "cancel":
                    cancels.append((option["command_id"], OwnerBinding(owner, entries[owner]["generation"])))
                elif option["kind"] == "request_replan":
                    replans.append(option)
            if self.mode == "shadow":
                self._record(snapshot, "shadow", choices=copy.deepcopy(selected))
                return
            if self.mode != "execute" or getattr(self.backend, "execution_allowed", False) is not True:
                raise RuntimeError("backend_execute_not_allowed")
            if replans:
                self._reject_decision(snapshot, decision, "backend_requested_replan")
                return
            if cancels:
                for cid, binding in cancels:
                    self.actions.cancel(cid, binding, "backend_cancel")
                self._record(snapshot, "cancel_requested")
                return  # mixed cancel/start requires a new snapshot after committed stop
            self._validate_response(snapshot, decision, retry=retry)
            if not starts:
                self._record(snapshot, "no_dispatch", choices=copy.deepcopy(selected))
                return
            goal, _, _ = self.goals.current()
            ttl = min(600000, max(1, (goal.expires_ns - self._clock()) // 1_000_000))
            dispatcher = self.actions.dispatcher
            # Serialize only admission authority, never persistence completion.
            with self.goals._lock, self.observations._lock:
                self._validate_response(snapshot, decision, retry=retry)
                for entry, action in starts:
                    _, reason = self.observations.relevant(action,
                        snapshot.goal["parameters"][action["action_id"]], dangerous=action["danger"] == "high")
                    if reason:
                        raise RuntimeError(reason)
                observed = {item["source_id"]: item for item in self.observations.request_observations(list(observed.values()))}
                dispatcher.update_context(ex_session=self.goals.ex_session, goal_id=snapshot.goal["goal_id"],
                    goal_revision=goal.revision, task_id=snapshot.goal["task_id"],
                    allowed_actions=snapshot.goal["allowed_actions"], bound_params=snapshot.goal["parameters"],
                    runtime_state=self.actions._runtime_state, catalog_revision=catalog.revision,
                    config_revision=self.actions._config_revision, environment_revision=self.actions._environment_revision,
                    ttl_ms=int(ttl), observations={sid: {"topic": self.observations._specs[sid]["topic"],
                        "fields": item["data"], "age_ms": item["age_ms"]} for sid, item in observed.items()})
                admitted = []
                try:
                    for entry, action in starts:
                        command = ActionCommand.parse({"schema_version": 1, "command_id": uuid.uuid4().hex,
                            "ex_session": self.goals.ex_session, "goal_id": snapshot.goal["goal_id"],
                            "goal_revision": goal.revision, "decision_id": snapshot.snapshot_id,
                            "owner": entry["owner"], "plugin_generation": entry["generation"],
                            "action_id": action["action_id"], "operation": "start",
                            "params": snapshot.goal["parameters"][action["action_id"]],
                            "lease_ms": min(int(ttl), action.get("max_duration_ms", 1000))})
                        if decision is None:
                            pipeline = self._pipeline_for(goal)
                            if pipeline is not None and pipeline.owns(goal):
                                pipeline.steps[-1]["action_submit_ns"] = self._clock()
                        future = self.actions.start(command)
                        admitted.append((command.command_id, entry["owner"], entry["generation"], future))
                except Exception:
                    self.request_stop("partial_dispatch_failure")
                    self._record(snapshot, "partial_execution", "partial_dispatch_failure",
                                 commands=[item[0] for item in admitted])
                    raise
            batch = {"snapshot_id": snapshot.snapshot_id, "commands": [item[0] for item in admitted], "rolled_back": False}
            self._dispatch_snapshot = snapshot
            self._batches.append(batch)
        # Await the admissions outside every state/runtime lock. An admitted
        # future is not the plugin's later accepted/succeeded event.
        # Admission receipts share one finite budget, independent of the
        # motion lease that still revokes queued or running native commands.
        admission_deadline = time.monotonic() + self._admission_timeout
        try:
            for cid, owner, generation, future in admitted:
                row = future.result(max(0.0, admission_deadline - time.monotonic()))
                if row.status in {ActionStatus.REJECTED, ActionStatus.UNKNOWN, ActionStatus.TIMED_OUT, ActionStatus.FAILED}:
                    # The committed row, including an immediate refusal, belongs
                    # to the same recovery path as an asynchronous owner report.
                    self._poll_rows()
                    self._progress()
                    return
        except Exception:
            self.request_stop("partial_dispatch_failure")
            batch["rolled_back"] = True
            self._record(snapshot, "partial_execution", "partial_dispatch_failure", commands=batch["commands"])
            raise
        self._record(snapshot, "admitted", commands=batch["commands"])
        if decision is None:
            try:
                self._observe_progress_rows()
            except Exception as exc:
                raise _ApplicationIOError(str(exc)) from exc

    def _settle_observed_stop(self) -> None:
        # Controller/lifecycle may have completed this stop on the synchronous
        # B02 path. Never replay it against a newer SDK context.
        goal, epoch, phase = self.goals.current()
        if (self.mode == "disabled" and goal is None and self.goals.pending_replace is None
                and phase == "stopping" and self._stop_pending
                and self.actions._stop_proof_epoch >= self._stop_dispatcher_epoch >= 0):
            self.goals.resolve_stop(epoch, True, activate=False)
            self._stop_pending = False
            self._update_stop("proven")

    def _owns_control(self) -> bool:
        goal, _, phase = self.goals.current()
        return (self.mode != "disabled" or goal is not None or self.goals.pending_replace is not None
                or phase in {"blocked", "stopping"})

    def _progress(self) -> None:
        with self._condition:
            if self._closed:
                return
            # First acknowledge only already-proven no-goal stops. The worker
            # may have been polling while B02 completed the synchronous stop.
            # This does not cancel, revoke a context or activate a goal.
            self._settle_observed_stop()
            if not self._owns_control():
                return
            if self.recovery.observe():
                return
            rows = {r.command_id: r for r in self._rows}
            for batch in self._batches:
                if not batch["rolled_back"] and any(rows.get(cid) and rows[cid].status in {
                        ActionStatus.REJECTED, ActionStatus.UNKNOWN, ActionStatus.TIMED_OUT, ActionStatus.FAILED}
                        for cid in batch["commands"]):
                    batch["rolled_back"] = True
                    if self.goals.phase == "active":
                        goal = self.goals.active
                        failed = (self.completion_hook is not None and goal is not None
                            and self.goals.pending_replace is None and any(
                                row.status == ActionStatus.FAILED and row.command_id in self._proven_uncertain
                                and not row.held_resources and row.event_seq > 0
                                and row.details.get("stop_evidence", {}).get("stopped") is True
                                for row, _ in self._current_rows(goal)))
                        if failed:
                            self.goals.stop("partial_owner_rejection", terminal_status="failed")
                            self._queue_stop()
                            self._condition.notify_all()
                        else:
                            self.request_stop("partial_owner_rejection")
                    # A stop already in progress owns the cancellation. Do not
                    # erase its pending replacement or revoke its epoch again.
                    self._record(None, "partial_execution", "partial_owner_rejection", commands=batch["commands"])
            goal, _, phase = self.goals.current()
            if any(r.status in UNCERTAIN and r.command_id not in self._proven_uncertain
                   for r in self._rows) and phase != "blocked" and (
                       goal is None or phase not in {"stopping", "pending_cancel"}):
                self.goals.block(PENDING)
                self._queue_stop()
                return
            if goal and phase == "active":
                current = self._current_rows(goal)
                required = set(goal.payload()["completion"].get("required_success_actions", []))
                succeeded = {cmd["action_id"] for row, cmd in current if row.status == ActionStatus.SUCCEEDED and row.event_seq > 0}
                if required and required <= succeeded:
                    self.goals.awaiting_llm(goal.revision, "completion_evidence_committed")
                    self._queue_stop()

    def _backend_loop(self) -> None:
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._closed or self._backend_input is not None
                                         or self._instruction_input is not None or self._primitive_request is not None
                                         or (self.recovery.job is not None and not self.recovery.job.started
                                             and not self.recovery.job.done))
                if self._closed:
                    self._settle_instruction_locked("unknown", "closed")
                    return
                snapshot = self._backend_input
                instruction = None
                primitive = None
                if snapshot is None:
                    instruction = self._instruction_input
                    self._instruction_input = None
                    # Mark the slot busy in the same lock acquisition so a
                    # second submit cannot slip in between pickup and start.
                    self._instruction_running = instruction
                    if instruction is None:
                        primitive = self._primitive_request
                        self._primitive_request = None
                        self._primitive_running = primitive
                        pipeline = self.primitives
                else:
                    self._backend_input = None
                backend = self.backend
                report = None
                if snapshot is None and primitive is None and instruction is None:
                    report = self.recovery.job
                    if report is None or report.done or report.started:
                        continue
                    report.started = self.recovery.reporting = True
            if report is not None:
                self.recovery.run_report(report, backend)
                continue
            if primitive is not None:
                try:
                    if pipeline is not None:
                        pipeline.bind_round(*primitive)
                except Exception:
                    pass  # The pipeline exposes the binding failure; never replay.
                finally:
                    with self._condition:
                        self._primitive_running = None
                        self._condition.notify_all()
                continue
            if instruction is not None:
                # Serialized with decide(): one non-thread-safe client, one thread.
                self._run_instruction_round(backend, instruction)
                continue
            self._trace("prepared", snapshot, snapshot=snapshot.to_dict(),
                        backend=self._backend_name, backend_type=type(backend).__name__,
                        service_generation=getattr(backend, "generation", None))
            try:
                prior_record = getattr(backend, "last_record", None)
            except Exception:
                prior_record = None
            try:
                result, error = backend.decide(DecisionSnapshot.parse(snapshot.to_dict())), None
            except Exception as exc:
                result, error = None, exc
            try:
                record = getattr(backend, "last_record", None)
                record_missing = False
                if isinstance(record, dict):
                    if record.get("snapshot_id") != snapshot.snapshot_id:
                        record, record_missing = None, True
                elif record is not None:
                    # Jev exposes a new immutable diagnostic record, not actual body bytes.
                    from dataclasses import asdict, is_dataclass
                    if record is prior_record or not is_dataclass(record):
                        record, record_missing = None, True
                    else:
                        record = asdict(record)
                else:
                    record_missing = True
            except Exception:
                record, record_missing = None, True
            try:
                trace_result = result.to_dict() if result is not None else None
            except Exception:
                trace_result = None
            self._trace("backend_returned", snapshot, record=record, record_missing=record_missing,
                        result=trace_result,
                        error_code=getattr(error, "code", type(error).__name__) if error else None)
            with self._condition:
                if self._closed:
                    return
                self._backend_result = (result, error)
                self._condition.notify_all()

    # -- upper-step input -------------------------------------------------

    def instruction_ready(self) -> tuple[bool, str]:
        """Explicit capability probe; never falls back to another backend."""

        if self._closed:
            return False, "closed"
        backend = self.backend
        if getattr(backend, "structured_only", False):
            if self.primitives is None:
                return False, self._primitive_reason
        elif getattr(backend, "text_action_only", False):
            if self.mode not in {"shadow", "execute"}:
                return False, "decision_disabled"
            if not self.text_action_status()[0]:
                return self.text_action_status()
        elif not callable(getattr(backend, "consume_instruction", None)):
            return False, "backend_unsupported"
        supports = getattr(backend, "supports_instruction_input", None)
        if callable(supports):
            try:
                if not supports():
                    return False, "backend_unsupported"
            except Exception:
                return False, "backend_unsupported"
        return True, ""

    def _instruction_busy_locked(self) -> str:
        if self.goals.phase in {"blocked", "stopping"} or self.actions.dispatcher.blocked:
            return "stop_not_proven"
        if self.primitives is not None and self.primitives.active:
            return "primitive_batch_active"
        if self._instruction_input is not None or self._instruction_running is not None:
            return "instruction_pending"
        if self._backend_input is not None or self._backend_result is not None:
            return "backend_busy"
        if self.goals.active is not None or self.goals.pending_replace is not None:
            # An existing goal keeps its authority; a new batch never preempts it.
            return "active_goal"
        return ""

    def primitive_input_status(self) -> tuple[bool, str]:
        with self._lock:
            return self._structured_primitives is not None, self._primitive_reason

    @property
    def primitives(self):
        return self._text_primitives if getattr(self.backend, "text_action_only", False) else self._structured_primitives

    def batch_status(self, batch_id=None, plan_id=None):
        with self._lock:
            pipeline = self.primitives
            current = pipeline.status() if pipeline else {}
            if batch_id is None or (current.get("batch_id"),current.get("plan_id")) == (batch_id,plan_id):
                return current
            return copy.deepcopy(self._batch_history.get((batch_id,plan_id),{}))

    def configure_text_actions(self, provider):
        with self._condition:
            if self._text_primitives is not None:
                raise RuntimeError("text_actions_already_configured")
            self._text_primitives = PrimitivePipeline(self, provider, None, text_input=True)

    def text_action_status(self):
        pipeline = self._text_primitives
        ready = pipeline is not None and pipeline.provider.catalog_ready
        return ready, "" if ready else "no_available_actions"

    def set_primitive_owner(self, owner, registry, *, owner_id=None, reason="primitive_provider_unavailable"):
        with self._condition:
            if owner is not None and owner is self._primitive_owner:
                return
            previous = self._structured_primitives
            if previous is not None:
                if (previous.owns(self.goals.active) or previous.owns(self.goals.pending_replace)):
                    self.request_stop("primitive_owner_changed")
                else:
                    previous.cancel("primitive_owner_changed")
            self._primitive_owner = None
            self._structured_primitives = None
            self._primitive_reason = reason
            if owner is not None:
                try:
                    provider = owner.create_primitive_provider(self.observations, registry)
                    if (not owner_id or not callable(getattr(provider, "bind_structured", None))
                            or not callable(getattr(provider, "execution_params", None))):
                        raise ValueError("invalid_structured_provider")
                    self._structured_primitives = PrimitivePipeline(self, provider, owner_id)
                except Exception:
                    self._primitive_reason = "invalid_structured_provider"
                else:
                    self._primitive_owner = owner
                    self._primitive_reason = ""
            self._condition.notify_all()

    def submit_instruction(self, batch, *, timeout_sec: float = 2.0, on_settled=None) -> dict:
        """Queue one immutable batch and wait at most ``timeout_sec`` for it.

        Returns ``{"phase": "injected"|"received"|"unknown"|"rejected"}``.  A
        ``received`` answer means the batch is still queued; ``on_settled`` is
        then called by the backend thread when the real outcome is known.
        """

        with self._condition:
            if self._closed:
                raise InstructionInputError("backend_unsupported", "closed")
            ready, reason = self.instruction_ready()
            if not ready:
                raise InstructionInputError("backend_unsupported", reason)
            busy = self._instruction_busy_locked()
            if busy:
                raise InstructionInputError("input_busy", busy)
            structured = [segment.structured_action_json is not None for segment in batch.segments]
            pipeline = None
            if getattr(self.backend, "structured_only", False):
                if not all(structured):
                    raise InstructionInputError("invalid_batch", "structured_action_required")
                pipeline = self.primitives
            elif any(structured):
                raise InstructionInputError("backend_unsupported", "structured_backend_required")
            elif getattr(self.backend, "text_action_only", False):
                pipeline = self.primitives
            if pipeline is not None:
                pipeline.begin(batch)
            self._instruction_input = (batch, self.config_revision, self._backend_name, on_settled, pipeline)
            self._instruction_result = None
            self._condition.notify_all()
            deadline = time.monotonic() + max(0.0, float(timeout_sec))
            while self._instruction_result is None and not self._closed:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._condition.wait(remaining)
            result = self._instruction_result
            if result is None:
                if self._closed:
                    return {"phase": "unknown", "detail": "closed"}
                return {"phase": "received", "detail": "queued"}
            self._instruction_result = None
            phase, detail = result
            return {"phase": phase, "detail": detail}

    def _settle_instruction_locked(self, phase: str, detail: str) -> None:
        """Resolve a waiter that is still blocked during close()."""

        pending = self._instruction_input
        self._instruction_input = None
        if pending is not None:
            callback = pending[3] if len(pending) > 3 else None
            if callable(callback):
                try:
                    callback(phase, detail)
                except Exception:
                    pass
        if self._instruction_result is None:
            self._instruction_result = (phase, detail)
            self._condition.notify_all()

    def _run_instruction_round(self, backend, instruction) -> None:
        batch, epoch, backend_name, on_settled, pipeline = instruction
        phase, detail = "unknown", ""
        if epoch != self.config_revision or backend_name != self._backend_name:
            # A configuration switch invalidated this generation; the new
            # session must not consume a batch prepared for the old one.
            phase, detail = "rejected", "session_mismatch"
        else:
            consume = getattr(backend, "consume_instruction", None)
            if pipeline is None and not callable(consume):
                phase, detail = "rejected", "backend_unsupported"
            else:
                try:
                    if pipeline is not None:
                        bound = pipeline.bind_round(batch.batch_id, 0)
                        phase = 'injected' if bound is not None else 'rejected'
                        detail = bound.get('model', '') if bound is not None else 'binding_canceled'
                    else:
                        outcome = consume(batch) or {}
                        phase = "injected" if outcome.get("accepted") is True else "rejected"
                        detail = str(outcome.get("detail") or outcome.get("model") or "")
                except Exception as exc:  # noqa: BLE001
                    code = getattr(exc, "code", None)
                    if isinstance(code, str) and code:
                        phase, detail = "rejected", code
                    elif isinstance(exc, ValueError) and pipeline is not None:
                        phase, detail = "rejected", "invalid_action"
                    else:
                        phase, detail = "unknown", type(exc).__name__
        with self._lock:
            self._instruction_rounds += 1
            self._last_instruction = {
                "batch_id": getattr(batch, "batch_id", ""),
                "phase": phase,
                "detail": detail,
                "backend": backend_name,
                "at": time.time(),
            }
        if callable(on_settled):
            try:
                on_settled(phase, detail)
            except Exception:
                pass
        with self._condition:
            self._instruction_running = None
            self._instruction_result = (phase, detail)
            self._condition.notify_all()

    def _completion_for(self, goal):
        pipeline = self._pipeline_for(goal)
        # A task-bound action still belongs to A.E.B. Its terminal result must
        # pass through the durable task journal, rather than a batch callback.
        if pipeline is self._task_primitive and pipeline is not None:
            return self.completion_hook
        if pipeline is not None and pipeline.owns(goal):
            return pipeline.complete
        return self.completion_hook

    def _finish_proven_completion(self, goal, epoch) -> None:
        """Post-stop hook; all refresh/journal I/O is outside safety locks."""
        hook = self._completion_for(goal)
        if hook is None or goal is None:
            return
        self._poll_rows()
        with self._condition, self.goals._lock, self.actions.dispatcher._lock:
            if (self.goals.active != goal or self.goals.revision != goal.revision
                    or self.goals.gate_epoch != epoch or self.goals.pending_replace is not None
                    or self.goals.phase != "awaiting_llm"
                    or self.goals.reason != "completion_evidence_committed"
                    or self._clock() >= goal.expires_ns
                    or self.actions.dispatcher._gate
                    or self.actions._stop_proof_epoch < self.actions.dispatcher._epoch):
                return
            current = self._current_rows(goal)
            required = set(goal.payload()["completion"].get("required_success_actions", []))
            succeeded = {cmd["action_id"] for row, cmd in current
                         if row.status == ActionStatus.SUCCEEDED and row.event_seq > 0}
            if (not required or not required <= succeeded
                    or any(row.status not in TERMINAL_STATUSES or row.held_resources for row, _ in current)):
                return
            summary = {"status": "succeeded", "reason_code": "completion_evidence_committed",
                "details": {"completion_evidence": {"verified": True,
                    "goal_id": goal.payload()["goal_id"], "goal_revision": goal.revision,
                    "required_actions": sorted(required), "succeeded_actions": sorted(succeeded),
                    "stop_proof_epoch": self.actions._stop_proof_epoch,
                    "commands": [{"command_id": row.command_id, "action_id": cmd["action_id"],
                                  "event_seq": row.event_seq, "status": row.status}
                                 for row, cmd in current]}}}
        hook(goal, epoch, summary)

    def _finish_proven_terminal(self, terminal) -> None:
        """Proven revoked goal only, after full stop; no persistence under locks."""
        goal, epoch, status, reason, _ = terminal
        self._poll_rows()
        with self._condition:
            rows = tuple(self._current_rows(goal))
            unresolved = any(row.held_resources or (row.status not in {
                ActionStatus.SUCCEEDED, ActionStatus.REJECTED, ActionStatus.CANCELED}
                and not (row.status in {ActionStatus.FAILED, ActionStatus.UNKNOWN, ActionStatus.TIMED_OUT}
                         and row.command_id in self._proven_uncertain)) for row in self._rows)
            recovery = self.recovery.last
            if (not recovery or recovery["goal_id"] != goal.payload()["goal_id"]
                    or recovery["goal_revision"] != goal.revision):
                recovery = None
            failed_commands = {row.command_id for row, _ in rows
                if row.status in UNCERTAIN and row.command_id in self._proven_uncertain
                and not row.held_resources and row.event_seq > 0
                and (recovery is not None or row.status == ActionStatus.FAILED
                     and row.details.get("stop_evidence", {}).get("stopped") is True)}
        if unresolved:
            with self._condition, self.goals._lock:
                if self.goals._terminal_stop == terminal and self.goals.gate_epoch == epoch:
                    self.goals.block("terminal_stop_requires_explicit_review")
            return
        rejection = (copy.deepcopy(self._decision_rejection[1])
            if self._decision_rejection is not None and self._decision_rejection[0] == terminal
            and status == "failed" and reason in {"low_confidence", "backend_requested_replan",
                                                 "bound_dispatch_rejected"} else None)
        if reason == "bound_dispatch_rejected" and (rows or rejection is None):
            return
        if reason == "action_replan_required":
            if not recovery:
                return
            if not recovery["robot_state"]:
                with self._condition:
                    if (self.goals._terminal_stop == terminal and self.goals.gate_epoch == epoch
                            and self.recovery.last is recovery):
                        self.recovery.start_report(goal, terminal)
                return
        if status == "failed" and not failed_commands and rejection is None and reason != "action_replan_required":
            return
        commands = []
        deadline = time.monotonic() + self._io_timeout
        for row, command in rows:
            if row.held_resources or (row.status not in {
                    ActionStatus.SUCCEEDED, ActionStatus.REJECTED, ActionStatus.CANCELED}
                    and not ((status == "failed" or recovery) and row.command_id in failed_commands)):
                with self._condition, self.goals._lock:
                    if self.goals._terminal_stop == terminal and self.goals.gate_epoch == epoch:
                        self.goals.block("terminal_stop_requires_explicit_review")
                return
            item = {"command_id": row.command_id, "ex_session": command["ex_session"],
                "goal_id": command["goal_id"],
                "goal_revision": command["goal_revision"], "status": row.status, "event_seq": row.event_seq}
            if row.status == ActionStatus.CANCELED or row.status in UNCERTAIN:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("terminal stop evidence deadline")
                proof = self.actions.ledger.stop_proof(
                    row.command_id, OwnerBinding(row.owner, row.generation)).result(remaining)
                if proof is None or proof.stopped is not True:
                    return
                item["stop_evidence"] = proof.to_dict()
            commands.append(item)
        failure_evidence = ([item for item in commands if item["command_id"] in failed_commands]
                            if status == "failed" else [])
        with self._condition, self.goals._lock, self.actions.dispatcher._lock:
            if (self._closed or self._completion_for(goal) is None or self.goals._terminal_stop != terminal
                    or self.goals.gate_epoch != epoch or self.goals.revision != goal.revision
                    or self.goals.pending_replace is not None or self.goals.phase != "stopping"
                    or self.actions.dispatcher._gate or self.actions.dispatcher.blocked
                    or self.actions._stop_proof_epoch < self.actions.dispatcher._epoch):
                return
            hook = self._completion_for(goal)
            proof_epoch = self.actions._stop_proof_epoch
            summary = {"status": status, "reason_code": reason,
                "details": {"stop_evidence": {"stopped": True, "source": "ex-framework",
                    "reference": self.goals.ex_session + ":" + str(proof_epoch)},
                    "terminal_evidence": {"verified": True, "goal_id": goal.payload()["goal_id"],
                        "goal_revision": goal.revision, "stop_proof_epoch": proof_epoch,
                        "dispatcher_epoch": self.actions.dispatcher._epoch, "commands": commands}}}
            if recovery is not None:
                summary["details"]["action_recovery"] = copy.deepcopy(recovery)
            if rejection is not None:
                summary["details"]["decision_rejection"] = rejection
            if status == "failed" and failed_commands:
                summary["details"]["failure_evidence"] = {"verified": True,
                    "goal_id": goal.payload()["goal_id"], "goal_revision": goal.revision,
                    "commands": failure_evidence}
        hook(goal, epoch, summary)

    def _process_control(self) -> None:
        """Bounded safety work independent of observation/backend reads."""
        with self._condition:
            if self._closed:
                return
            self._settle_observed_stop()
            if self.goals.expire():
                self._queue_stop()
            review, self._review_future = self._review_future, None
            epoch = self.goals.gate_epoch
            stopping = self._stop_pending
            if stopping and self._stop_attempt_epoch != epoch:
                self._stop_attempt_epoch = epoch
                self._stop_attempts = 0
                self._next_stop_time = 0
                self._stop_request_retry = False
            if stopping and time.monotonic() >= self._next_stop_time:
                self._stop_pending = False
            else:
                stopping = False
            reason = self.goals.reason
            stop_dispatcher_epoch = self._stop_dispatcher_epoch
            goal, _, phase = self.goals.current()
            passive_stop = (self.mode == "disabled" and goal is None and self.goals.pending_replace is None
                            and phase == "stopping")
            if review is not None and not review.set_running_or_notify_cancel():
                review = None
            if review is not None and (self.goals.reason == PENDING or self.recovery.pending is not None):
                review.set_exception(RuntimeError(PENDING))
                review = None
            if review is not None:
                self._queue_stop(new_request=True)
                self._stop_operation["reason"] = "explicit_review"
                self._stop_pending = False
                self._update_stop("running")
            elif stopping:
                self._stop_attempts += 1
                self._update_stop("running", self._stop_error)
            operation_id = self._stop_operation["operation_id"] if self._stop_operation else None
            attempt, retry_request = self._stop_attempts, self._stop_request_retry
        if review is not None:
            try:
                if not self.actions.stop_actions("explicit_review"):
                    raise RuntimeError(self.actions._last_error or "stop_not_proven")
                self.actions.dispatcher.review_stops().result(self._io_timeout)
                with self._condition:
                    if self._closed or not self._stop_is_current(operation_id, epoch) or not self.goals.reviewed(epoch):
                        raise RuntimeError("review_superseded")
                    self._stop_pending = False
                    self._update_stop("proven")
                review.set_result({"ok": True, "new_authorization_required": True})
            except Exception as exc:
                with self._condition:
                    if not self._closed and self._stop_is_current(operation_id, epoch):
                        self._update_stop("failed", f"stop review unavailable: {type(exc).__name__}: {exc}")
                        # A failed review must not consume an independent stop.
                        if stopping:
                            self._stop_pending = True
                            self._update_stop("requested", self._stop_error)
                review.set_exception(exc)
            return
        if not stopping:
            return
        controlled = self.completion_hook is not None and self.actions.control_mode == "decision"
        try:
            if attempt == 1:
                proven = (self.actions.stop_actions(reason, decision_controlled=True) if controlled else
                          self.actions.stop_actions(reason, after_epoch=stop_dispatcher_epoch)
                          if passive_stop else self.actions.stop_actions(reason))
            else:
                if retry_request:
                    # A failed request scan may never have reached cancel. Retry
                    # only that request, never on every subsequent poll failure.
                    if controlled:
                        self.actions.request_stops(reason, decision_controlled=True)
                    else:
                        self.actions.request_stops(reason)
                proven = self.actions.await_stop_proof(reason)
            retry_request = not proven and "unavailable" in (self.actions._last_error or "")
            error = "" if proven else self.actions._last_error or "stop_not_proven"
        except Exception as exc:
            proven = False
            retry_request = True
            error = f"stop request unavailable: {type(exc).__name__}: {exc}"
        with self._condition:
            incident = self.recovery.pending
            if incident is not None and not self.recovery.current(incident):
                incident = None
        if incident is not None and proven:
            self.recovery.review(incident, operation_id)
            return
        with self._condition:
            if self._closed or not self._stop_is_current(operation_id, epoch):
                return  # a new explicit intent keeps its own pending flag
            self._stop_request_retry = retry_request
            if controlled and proven and self.actions.dispatcher.blocked:
                if self.goals.phase != "blocked":
                    self.goals.block("action_fault_requires_explicit_review")
                self._update_stop("proven")
                return  # full physical proof never clears an independent fault latch
            phase_before = self.goals.phase
            terminal = self.goals._terminal_stop
            terminal_hook = (terminal is not None and self._completion_for(terminal[0]) is not None
                             and terminal[1] == epoch and phase_before == "stopping")
            activated = self.goals.resolve_stop(epoch, proven,
                activate=self.mode != "disabled" and self.actions.control_mode == "decision" and
                self.actions._runtime_state in {"ready", "running"}) if (
                    phase_before != "awaiting_llm" and not terminal_hook) else False
            if not proven:
                if terminal_hook and terminal[2] == "canceled":
                    self.recovery.hold_cancel(terminal)
                # resolve_stop already marks an ordinary failed stop blocked;
                # do not revoke/change goal epoch repeatedly while proving it.
                if self.goals.phase != "blocked":
                    self.goals.block("stop_not_proven")
                self._stop_attempt_epoch = self.goals.gate_epoch
                self._stop_pending = self._stop_attempts < 3
                self._next_stop_time = time.monotonic() + 0.1 * 2 ** (self._stop_attempts - 1)
                self._update_stop("requested" if self._stop_pending else "failed", error)
                if not self._stop_pending and incident is not None:
                    self.recovery.waiting(incident)
            elif not activated:
                self._update_stop("proven")
        if proven and terminal_hook:
            self._finish_proven_terminal(terminal)
        if proven and phase_before == "awaiting_llm":
            self._finish_proven_completion(goal, epoch)
        if activated:
            try:
                self.actions.dispatcher.review_stops().result(self._io_timeout)
                with self._condition, self.goals._lock:
                    if self._closed or not self._stop_is_current(operation_id, epoch):
                        return
                    if (self.goals.phase == "active" and self.mode == "execute"
                            and getattr(self.backend, "execution_allowed", False) is True):
                        self.actions.dispatcher.set_gate(True)
                    self._update_stop("proven")
                self._dirty = True
            except Exception as exc:
                with self._condition:
                    if self._closed or not self._stop_is_current(operation_id, epoch):
                        return
                    if self.goals.phase != "blocked":
                        self.goals.block("dispatcher_review_failed")
                    self._update_stop("failed", f"dispatcher review unavailable: {type(exc).__name__}: {exc}")

    def _step(self) -> None:
        now = self._clock()
        if self.environment is not None:
            self._environment_snapshot = self.environment.snapshot()
        catalog = self.catalog.snapshot_if_changed(self._last_catalog_revision)
        if catalog is not None:
            self.observations.configure(catalog.entries)
            if self._last_catalog_revision >= 0 and self.goals.current()[0] is not None:
                self.request_stop("catalog_revision_changed")
            self._last_catalog_revision = catalog.revision
            self._dirty = True
        framework = (self.actions._runtime_state, self.actions._config_revision,
                     self.actions._environment_revision, self.actions.control_mode)
        if (self._last_framework_versions is not None and framework != self._last_framework_versions
                and (self.goals.current()[0] is not None or self.goals.pending_replace is not None)):
            self.request_stop("framework_versions_changed")
        self._last_framework_versions = framework
        with self._condition:
            self._settle_observed_stop()
        if now - self._last_poll_ns >= 20_000_000:
            self._observe_progress_rows()
            self._last_poll_ns = now
            self._progress()
        self._process_control()
        self.recovery.publish_ready()
        with self._condition:
            snapshot = self._live_snapshot
            if snapshot and now - snapshot.created_monotonic_ns >= self._timeout_ns and not self._timed_out:
                self._timed_out = True
                self._record(snapshot, "discarded", "backend_timeout_live_request_retained")
                self._failures = min(8, self._failures + 1)
                self._next_request_ns = now + min(30_000_000_000, self._interval_ns * 2**self._failures)
            response = self._backend_result
            if response is not None:
                self._backend_result = None
                timed_out = self._timed_out
                self._live_snapshot = None
                self._timed_out = False
                self._backend_applying = True
            else:
                timed_out = False
        if response is not None:
            try:
                result, error = response
                if timed_out:
                    self._record(snapshot, "discarded", "backend_late_after_timeout")
                elif error is not None:
                    self._record(snapshot, "discarded", f"backend_error:{type(error).__name__}")
                    self._failures = min(8, self._failures + 1)
                    self._next_request_ns = now + min(30_000_000_000, self._interval_ns * 2**self._failures)
                else:
                    try:
                        self._apply(snapshot, BackendDecision.parse(result.to_dict()))
                    except (_ApplicationIOError, OSError, FutureTimeout, LedgerBusy, LedgerClosed, LedgerFault, DispatcherBusy):
                        # Preserve upstream worker-fault handling while the local
                        # finally block releases the backend-switch application gate.
                        raise
                    except Exception as exc:
                        reason = exc.error.code + ":" + exc.error.path if isinstance(exc, ContractError) else str(exc)
                        self._record(snapshot, "discarded", reason)
                    else:
                        self._failures = 0
            finally:
                with self._condition:
                    self._backend_applying = False
        with self._condition:
            goal, _, phase = self.goals.current()
            pipeline = self._pipeline_for(goal)
            bound_goal = pipeline is not None and pipeline.owns(goal)
            wait = self._feedback_wait
            if wait is not None and (not bound_goal or wait.pipeline is not pipeline
                    or wait.snapshot.goal["goal_id"] != goal.payload()["goal_id"]
                    or wait.snapshot.versions.goal_revision != goal.revision):
                self._feedback_wait = wait = None
            if bound_goal:
                if (phase != "active" or pipeline.phase != "running" or pipeline.goal_id != goal.payload()["goal_id"]
                        or pipeline.steps[-1].get("action_submit_ns") is not None or self._current_rows(goal)):
                    self._feedback_wait = None
                    return
                if wait is not None:
                    snapshot = wait.snapshot
                else:
                    if pipeline.steps[-1].get("dispatch_attempted"):
                        return
                    pipeline.steps[-1]["dispatch_attempted"] = True
                    snapshot = self.build_snapshot()
            elif (self._live_snapshot is None and self._dirty and now >= self._next_request_ns
                    and self._instruction_input is None and self._instruction_running is None
                    and self._primitive_request is None and self._primitive_running is None):
                self._dirty = False
                snapshot = self.build_snapshot()
                if snapshot and snapshot.owners:
                    self._live_snapshot = snapshot
                    self._backend_input = snapshot
                    self._next_request_ns = now + self._interval_ns
                    self._condition.notify_all()
        if bound_goal and snapshot is not None:
            try:
                if wait is not None and not wait.ready(self.observations, self._clock()):
                    return  # Resume on the next notification or tick, without holding locks.
                self._apply(snapshot, None)
                self._feedback_wait = None
            except (OSError, FutureTimeout, _ApplicationIOError, LedgerBusy, LedgerClosed, LedgerFault, DispatcherBusy):
                self._feedback_wait = None
                raise
            except Exception as exc:
                self._feedback_wait = None
                if (wait is None and isinstance(exc, ExpiredBindingFeedback)
                        and self._defer_bound_feedback(snapshot, pipeline, exc)):
                    return
                if self._reject_bound_dispatch(snapshot, pipeline, exc):
                    return
                with self._condition:
                    if pipeline.active and pipeline.owns(self.goals.current()[0]):
                        self.request_stop("bound_dispatch_rejected")
                        pipeline.phase, pipeline.reason = "rejected", str(exc)[:128]
                        pipeline.steps[-1].update(state="rejected", reason=pipeline.reason)
                self._record(snapshot, "discarded", str(exc))

    def _run(self) -> None:
        while True:
            with self._condition:
                if self._closed:
                    return
            try:
                self._process_control()
                self._step()
                if self.primitives is not None:
                    self.primitives.tick()
            except Exception as exc:
                with self._condition:
                    if self._closed:
                        return
                    self._settle_observed_stop()
                    owns_control = self._owns_control()
                    if owns_control and self.goals.phase != "blocked":
                        self.goals.block(f"decision_worker_error:{type(exc).__name__}")
                        self._queue_stop()
                    self._record(None, "blocked" if owns_control else "observation_error", str(exc))
            with self._condition:
                if not self._closed:
                    self._condition.wait(timeout=0.01)

    def status(self) -> dict:
        with self._lock:
            with self.actions.dispatcher._lock:
                gate = self.actions.dispatcher._gate
            commands = [{"command_id": r.command_id, "owner": r.owner, "generation": r.generation,
                         "status": r.status, "held_resources": list(r.held_resources)}
                        for r in self._rows if r.status not in {ActionStatus.SUCCEEDED, ActionStatus.REJECTED}]
            return {"mode": self.mode, "execution_allowed": getattr(self.backend, "execution_allowed", False) is True,
                    "goals": self.goals.status(), "gate_open": gate,
                    "blocked": self.goals.phase == "blocked" or self.actions.dispatcher.blocked,
                    "control_mode": self.actions.control_mode, "unresolved": commands[:128],
                    "error": self._last_error, "stop_error": self._stop_error,
                    "stop": copy.deepcopy(self._stop_operation),
                    "stop_attempts": self._stop_attempts, "faults": list(self.actions.dispatcher.faults),
                    "action_recovery": copy.deepcopy(self.recovery.last),
                    "backend_live": self._live_snapshot is not None, "backend_timed_out": self._timed_out,
                    "backend": {"name": self._backend_name, "type": type(self.backend).__name__,
                                "switching": self._backend_switch is not None,
                                "cleanup_error": self._backend_cleanup_error},
                    "backend_applying": self._backend_applying,
                    "management_trace_dropped": self._management_trace_dropped,
                    "config_revision": self.config_revision, "decisions": copy.deepcopy(list(self._decisions)),
                    "catalog_revision": self.catalog.snapshot().revision,
                    "environment_revision": self.actions._environment_revision,
                    "instruction": {
                        "ready": self.instruction_ready()[0],
                        "reason": self.instruction_ready()[1],
                        "rounds": self._instruction_rounds,
                        "last": copy.deepcopy(self._last_instruction),
                    },
                    "primitives": self.primitives.status() if self.primitives is not None else None,
                    "closed": self._closed}

    def snapshot(self) -> dict | None:
        with self._lock:
            return self._last_snapshot.to_dict() if self._last_snapshot else None

    def close(self, timeout: float = 3) -> None:
        with self._lock:
            if self._closed:
                return
        receipt = self.request_stop("decision_service_close")
        with self._condition:
            self._closed = True
            # Release any caller still waiting on a queued instruction round.
            self._settle_instruction_locked("unknown", "closed")
            self._condition.notify_all()
        errors = []
        try:
            self.backend.close()
        except Exception as exc:
            errors.append(exc)
        try:
            proven = self.actions.stop_actions("decision_service_close")
            with self._condition:
                if self._stop_is_current(receipt["operation_id"], receipt["gate_epoch"]):
                    if not proven:
                        self.goals.block("close_stop_not_proven")
                    self._update_stop("proven" if proven else "failed",
                                      "" if proven else self.actions._last_error or "close_stop_not_proven")
        except Exception as exc:
            with self._condition:
                if self._stop_is_current(receipt["operation_id"], receipt["gate_epoch"]):
                    self.goals.block("close_stop_not_proven")
                    self._update_stop("failed", f"stop close unavailable: {type(exc).__name__}: {exc}")
            errors.append(exc)
        for worker in (self._backend_worker, self._control):
            try:
                worker.join(timeout)
            except Exception as exc:
                errors.append(exc)
        try:
            self.observations.close()
        except Exception as exc:
            errors.append(exc)
        with self._condition:
            review, self._review_future = self._review_future, None
        if review is not None and review.set_running_or_notify_cancel():
            review.set_exception(RuntimeError("decision service closed"))
        if self._backend_worker.is_alive() or self._control.is_alive():
            errors.append(TimeoutError("decision worker did not cooperate with close"))
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise ShutdownErrors("Decision service shutdown failed", errors)
