"""Declared ROS ports with independent bounded queues. TopicBus is never used here."""
from __future__ import annotations
import copy
import threading
import time
import uuid
import sys
from collections import deque
from dataclasses import dataclass
from typing import Any
from .contracts import DIAGNOSTICS_DEFAULTS, parse_ports, normalize_bindings
# B03 §2: contract types and the pure validator. Importing them never imports ROS;
# the formal entry is send_controlled_goal, while send_goal stays LEGACY.
from .command_contract import (CommandContractError, CommandContractSeams,
                               ControlledGoalRef, ControlledGoalRequest,
                               ControlledSendFacts, SendPermitRejected,
                               validate_controlled_goal)

class RosBindingError(RuntimeError): pass
class RosUnavailableError(RosBindingError): pass

@dataclass(frozen=True, slots=True)
class RosPublishResult:
    status: str
    message: str = ""
    @property
    def accepted(self): return self.status == "queued"

@dataclass(frozen=True, slots=True)
class RosReceivedMessage:
    message: Any
    received_monotonic_ns: int
    generation: int
    binding_generation: int = 0
    size_bytes: int = 0
    stop_token: str | None = None
    source_id: str | None = None


DATA_HEALTH = ("not_monitored", "disabled", "paused", "unavailable", "warming_up",
               "no_data", "receiving", "stale", "unknown")

def health_evaluator():
    """B00 pure rules are merged separately; until then health stays unknown, never green."""
    try:
        from ..diagnostics.rules import evaluate_port_health
    except Exception:
        return None
    return evaluate_port_health


def message_size(message, limit):
    """Bounded estimate of retained memory without copying ROS byte arrays."""
    pending, seen, size, visited = [message], set(), 0, 0
    while pending:
        value = pending.pop()
        if id(value) in seen:
            continue
        seen.add(id(value))
        size += sys.getsizeof(value)
        visited += 1
        if size > limit or visited > 4096:
            return limit + 1
        if isinstance(value, (list, tuple)):
            if len(value) + len(pending) > 4096:
                return limit + 1
            pending.extend(value)
        elif isinstance(value, dict):
            if len(value) * 2 + len(pending) > 4096:
                return limit + 1
            pending.extend(value.keys())
            pending.extend(value.values())
        elif not isinstance(value, (str, bytes, bytearray, int, float, bool, type(None))):
            slots = getattr(type(value), '__slots__', ())
            if isinstance(slots, str):
                slots = (slots,)
            pending.extend(getattr(value, name) for name in slots if hasattr(value, name))
            if hasattr(value, '__dict__'):
                pending.append(vars(value))
    return size

class _Port:
    def __init__(self, facade, declaration, binding):
        self.facade = facade
        self.declaration = declaration
        self.binding = copy.deepcopy(binding)
        self.endpoint_id = f"{facade.owner_id}:{declaration['id']}"
        self.lock = threading.RLock()
        self.queue = deque()
        self.native = None
        self.message_type = None
        self.generation = 0
        # The binding generation must identify the *binding incarnation*, not a small
        # per-object counter. A closed port's handle is removed, so recreating the same
        # port id builds a brand-new object; a counter that restarted at 0 would replay
        # the closed port's exact number and make an already-issued authorization match
        # again. Every incarnation therefore draws from one monotonic facade sequence --
        # see ``renew_binding_generation`` for why nothing may do ``+= 1`` instead.
        # A fresh object continues its port id's last allocated value (0 the first
        # time), so the first attach still allocates 1 and a recreated port cannot
        # restart below a value a closed incarnation already handed out.
        self.binding_generation = facade._binding_counts.get(declaration["id"], 0)
        self.queue_bytes = 0
        self.mirrors = 0
        self.mirrored_sample = None
        self.in_flight = 0
        self.graph_peers = 0
        self.binding_received = 0
        self.qos_compatibility = []
        self.reason_code = None
        self._rate_at = time.monotonic()
        self._rate_count = 0
        self._rate_hz = 0.0
        self.state = "waiting_environment" if binding["enabled"] else "disabled"
        self.reason = None
        self.closed = False
        self.matched = None
        self.resolved_topic = None
        # C01 §2: current-binding and current-observation-window evidence. All new
        # durations use monotonic_ns so wall-clock jumps cannot move alarm windows.
        self.diagnostics_policy = copy.deepcopy(declaration.get("diagnostics") or dict(DIAGNOSTICS_DEFAULTS))
        self.monitoring_active = False
        self.monitoring_epoch = 0
        self.bound_monotonic_ns = None
        self.monitoring_started_monotonic_ns = None
        self.last_receive_monotonic_ns = None
        self.last_consume_monotonic_ns = None
        self.window_received = 0
        self.stats = dict.fromkeys(("rx_received", "rx_consumed", "tx_queued", "tx_published", "queue_dropped", "expired", "rejected", "error_count", "oversized", "queue_peak_bytes"), 0)
        self.last_message_at = None

    @property
    def monitored(self):
        """Periodic diagnostics are subscribe-only; publish traffic never proves receipt."""
        return self.diagnostics_policy["mode"] == "periodic" and self.declaration["direction"] == "subscribe"

    def renew_binding_generation(self) -> int:
        """Allocate this port's next binding incarnation from the facade sequence.

        This is the only supported way to change ``binding_generation``. A local
        ``+= 1`` on a recreated object would restart at the same small number and let a
        closed port's authorization match again, so every renewal goes through the
        facade. The counter is **per declared port id**: a port's own first binding is
        still ``0 -> 1`` and a plain rebind still adds exactly one, while a new object
        for the same id continues the old id's sequence instead of replaying it.

        No lock is taken. Only this method mutates the table, and it is called under
        ``port.lock`` (constructor aside, which only peeks); distinct ports use distinct
        keys. Taking ``facade._lock`` here would invert the ``facade._lock ->
        port.lock`` order that ``_port_facts`` relies on.
        """
        port_id = self.declaration["id"]
        value = self.facade._binding_counts.get(port_id, 0) + 1
        self.facade._binding_counts[port_id] = value
        self.binding_generation = value
        return value

    def _reset_window_evidence(self):
        self.window_received = 0
        self.last_receive_monotonic_ns = None
        self.last_consume_monotonic_ns = None

    def mark_bound(self, now_ns=None):
        """Called by the adapter once the native endpoint exists: new binding, new evidence."""
        now_ns = time.monotonic_ns() if now_ns is None else int(now_ns)
        with self.lock:
            self.bound_monotonic_ns = now_ns
            self.binding_received = 0
            self._reset_window_evidence()
            # The window starts at the later of binding success and this RUNNING round.
            self.monitoring_started_monotonic_ns = now_ns if self.monitoring_active else None
            return now_ns

    def set_diagnostics_activity(self, active, now_ns=None):
        """B08 syncs runtime/environment expectation here. Same value never extends grace."""
        if not isinstance(active, bool):
            raise ValueError("diagnostics activity must be boolean")
        now_ns = time.monotonic_ns() if now_ns is None else int(now_ns)
        with self.lock:
            if active == self.monitoring_active:
                return self.monitoring_epoch
            self.monitoring_active = active
            self._reset_window_evidence()
            if active:
                self.monitoring_epoch += 1
                self.monitoring_started_monotonic_ns = (
                    max(self.bound_monotonic_ns, now_ns) if self.bound_monotonic_ns is not None else None)
            else:
                self.monitoring_started_monotonic_ns = None
            return self.monitoring_epoch

    def _sample_locked(self, now_ns):
        return {
            "endpoint_id": self.endpoint_id,
            "plugin_id": self.facade.plugin_id,
            "port_id": self.declaration["id"],
            "direction": self.declaration["direction"],
            "owner_generation": self.facade.owner_id,
            "environment_generation": self.generation,
            "binding_generation": self.binding_generation,
            "monitoring_epoch": self.monitoring_epoch,
            "desired_enabled": self.binding["enabled"],
            "resource_created": self.native is not None,
            "state": self.state,
            "reason_code": self.reason_code,
            "diagnostics_policy": copy.deepcopy(self.diagnostics_policy),
            "monitoring_active": self.monitoring_active,
            "bound_monotonic_ns": self.bound_monotonic_ns,
            "monitoring_started_monotonic_ns": self.monitoring_started_monotonic_ns,
            "last_receive_monotonic_ns": self.last_receive_monotonic_ns,
            "last_consume_monotonic_ns": self.last_consume_monotonic_ns,
            "binding_received": self.binding_received,
            "rx_received": self.stats["rx_received"],
            "rx_consumed": self.stats["rx_consumed"],
            "graph_peer_count": self.graph_peers,
            "matched_peer_count": self.matched,
            "qos_compatibility": copy.deepcopy(self.qos_compatibility),
            "topic": self.resolved_topic or self.binding["topic"],
            "effective_qos": copy.deepcopy(self.binding["qos"]),
        }

    def diagnostics_sample(self, now_ns=None):
        """C01 §9 flat facts only: no native/node/message objects leave this method."""
        now_ns = time.monotonic_ns() if now_ns is None else int(now_ns)
        with self.lock:
            return self._sample_locked(now_ns)

    def _diagnostics_locked(self, now_ns):
        def age(then):
            return None if then is None else max(0, now_ns - then) / 1_000_000_000
        return {
            "policy": copy.deepcopy(self.diagnostics_policy),
            "monitoring_active": self.monitoring_active,
            "monitoring_epoch": self.monitoring_epoch,
            "binding_received": self.binding_received,
            "receive_age_sec": age(self.last_receive_monotonic_ns),
            "consume_age_sec": age(self.last_consume_monotonic_ns),
            "monitoring_age_sec": age(self.monitoring_started_monotonic_ns),
            "reason_code": self.reason_code,
        }

    def _evaluate_health(self, sample, now_ns):
        """Structural `not_monitored` is definitional; every other value needs B00 rules."""
        if not (sample["diagnostics_policy"]["mode"] == "periodic" and sample["direction"] == "subscribe"):
            return "not_monitored", {}
        evaluator = health_evaluator()
        if evaluator is None:
            return "unknown", {"reason_code": "health_rules_unavailable"}
        try:
            evaluated = evaluator(sample, now_ns=now_ns)
        except Exception:
            return "unknown", {"reason_code": "health_rules_failed"}
        if not isinstance(evaluated, dict) or evaluated.get("data_health") not in DATA_HEALTH:
            return "unknown", {"reason_code": "health_rules_invalid"}
        extra = evaluated.get("diagnostics")
        return evaluated["data_health"], extra if isinstance(extra, dict) else {}

    def status(self):
        now_ns = time.monotonic_ns()
        with self.lock:
            now = now_ns / 1_000_000_000
            count = self.stats['rx_received'] if self.declaration['direction'] == 'subscribe' else self.stats['tx_published']
            if now - self._rate_at >= 0.5:
                self._rate_hz = (count - self._rate_count) / (now - self._rate_at)
                self._rate_at, self._rate_count = now, count
            sample = self._sample_locked(now_ns)
            diagnostics = self._diagnostics_locked(now_ns)
            result = {
                "endpoint_id": self.endpoint_id, "owner_generation": self.facade.owner_id,
                "plugin_id": self.facade.plugin_id, "port_id": self.declaration["id"],
                "direction": self.declaration["direction"], "environment_generation": self.generation,
                "binding_generation": self.binding_generation,
                "requested_topic": self.binding["topic"], "resolved_topic": self.resolved_topic,
                "topic": self.resolved_topic or self.binding["topic"], "message_type": self.binding["message_type"],
                "desired_enabled": self.binding["enabled"], "resource_created": self.native is not None,
                "state": self.state, "status": self.state, "message": self.reason,
                "reason_code": self.reason_code,
                "effective_qos": copy.deepcopy(self.binding["qos"]), "local_queue_policy": dict(self.declaration["queue"]),
                "matched_peer_count": self.matched, "queue_depth": len(self.queue),
                "graph_peer_count": self.graph_peers, "qos_compatibility": copy.deepcopy(self.qos_compatibility),
                "queue_bytes": self.queue_bytes, "rate_hz": round(self._rate_hz, 2), "in_flight": self.in_flight,
                "last_message_at": self.last_message_at, **self.stats,
            }
        # Pure rules run outside the port lock: they never touch runtime/manager state.
        data_health, extra = self._evaluate_health(sample, now_ns)
        diagnostics.update(extra)
        result["data_health"] = data_health
        result["diagnostics"] = diagnostics
        return result

    def unavailable(self, reason="waiting_environment"):
        with self.lock:
            self.native = self.message_type = None
            self.mirrored_sample = None
            self.discard_queue()
            self.renew_binding_generation()
            self.matched = None
            self.resolved_topic = None
            self.state = "closed" if self.closed else ("disabled" if not self.binding["enabled"] else reason)
            self.reason = None
            self.reason_code = None
            self.graph_peers = 0
            self.binding_received = 0
            self.qos_compatibility = []
            # Detach/close revokes the binding and the window; monitoring_active stays as
            # the runtime expectation so the port can still report `unavailable`.
            self.bound_monotonic_ns = None
            self.monitoring_started_monotonic_ns = None
            self._reset_window_evidence()

    def receive(self, message, generation, binding_generation=None, source_id=None):
        with self.lock:
            if self.closed or self.native is None or self.generation != generation: return
            if binding_generation is not None and binding_generation != self.binding_generation: return
            # One monotonic reading stamps both the transport arrival and the queued item.
            now_ns = time.monotonic_ns()
            self.stats["rx_received"] += 1
            self.binding_received += 1
            self.window_received += 1
            self.last_receive_monotonic_ns = now_ns
            self.last_message_at = time.time()
            size = message_size(message, self.declaration['queue']['max_message_bytes'])
            item = RosReceivedMessage(message, now_ns, generation, self.binding_generation, size, source_id=source_id)
            if self._enqueue(item) and self.mirrors:
                self.mirrored_sample = item

    def discard_queue(self):
        with self.lock:
            self.queue.clear()
            self.queue_bytes = 0

    def _pop(self):
        item = self.queue.popleft()
        self.queue_bytes -= item.size_bytes
        return item

    def _enqueue(self, item):
        policy = self.declaration["queue"]
        if item.size_bytes > policy['max_message_bytes'] or item.size_bytes > policy['max_bytes']:
            self.stats['oversized'] += 1
            self.stats['queue_dropped'] += 1
            return False
        while len(self.queue) >= policy["capacity"] or self.queue_bytes + item.size_bytes > policy['max_bytes']:
            if policy["overflow"] == "reject_new":
                self.stats["queue_dropped"] += 1
                return False
            self._pop()
            self.stats["queue_dropped"] += 1
        self.queue.append(item)
        self.queue_bytes += item.size_bytes
        self.stats['queue_peak_bytes'] = max(self.stats['queue_peak_bytes'], self.queue_bytes)
        return True

    def expired(self, item):
        age = self.declaration["queue"]["max_age_ms"]
        return item.generation != self.generation or item.binding_generation != self.binding_generation or (age > 0 and time.monotonic_ns() - item.received_monotonic_ns > age * 1000000)

    def get_nowait(self):
        with self.lock:
            while self.queue:
                item = self._pop()
                if self.expired(item):
                    self.stats["expired"] += 1
                    continue
                self.stats["rx_consumed"] += 1
                # Only a real, unexpired hand-off proves business consumption.
                self.last_consume_monotonic_ns = time.monotonic_ns()
                return item
        return None

    def take_latest(self):
        with self.lock:
            if len(self.queue) > 1:
                self.stats["queue_dropped"] += len(self.queue) - 1
                last = self.queue[-1]
                self.discard_queue()
                self.queue.append(last)
                self.queue_bytes = last.size_bytes
            return self.get_nowait()

    def new_message(self):
        with self.lock:
            if self.native is None or self.closed: raise RosUnavailableError(self.reason or self.state)
            return self.message_type()

    def publish(self, message, *, stop=False):
        with self.lock:
            manager = self.facade.environment_manager
            stop_token = manager.stop_permission(self.facade) if stop and manager else None
            if stop and (not stop_token):
                self.stats['rejected'] += 1
                return RosPublishResult('stop_not_authorized')
            if self.closed or self.native is None or not manager or (not manager.accepting and not stop_token):
                return RosPublishResult("unavailable", self.reason or self.state)
            if not stop_token and self.declaration["requires_runtime_running"] and not manager.runtime_running():
                self.stats["rejected"] += 1
                self.discard_queue()
                return RosPublishResult("runtime_inactive")
            if not isinstance(message, self.message_type):
                self.stats["rejected"] += 1
                return RosPublishResult("invalid_type", self.binding["message_type"])
            size = message_size(message, self.declaration['queue']['max_message_bytes'])
            if not self._enqueue(RosReceivedMessage(message, time.monotonic_ns(), self.generation, self.binding_generation, size, stop_token)):
                self.stats["rejected"] += 1
                return RosPublishResult('rejected_size' if size > self.declaration['queue']['max_message_bytes'] else "rejected_full")
            self.stats["tx_queued"] += 1
            return RosPublishResult("queued")

    def flush_one(self):
        # Called only on this port's ROS execution lane; no TopicBus callbacks.
        with self.lock:
            manager = self.facade.environment_manager
            if self.closed or self.native is None or not manager:
                self.discard_queue()
                return
            if not self.queue: return
            item = self._pop()
            authorized_stop = bool(item.stop_token and manager.stop_token_valid(item.stop_token, self.facade.owner_id))
            if (item.stop_token and not authorized_stop) or (not item.stop_token and not manager.accepting):
                self.stats['rejected'] += 1
                return
            if self.expired(item):
                self.stats["expired"] += 1
                if item.stop_token:
                    manager.stop_failed('stop message expired before publication')
                return
            if not authorized_stop and self.declaration["requires_runtime_running"] and not manager.runtime_running():
                self.discard_queue()
                self.stats["rejected"] += 1
                return
            native = self.native
            self.in_flight += 1
        try:
            native.publish(item.message)
        except Exception as exc:
            with self.lock:
                self.stats["error_count"] += 1
                self.state, self.reason = "error", str(exc)
            if authorized_stop:
                manager.stop_failed(str(exc))
        else:
            with self.lock:
                self.stats["tx_published"] += 1
                self.last_message_at = time.time()
        finally:
            with self.lock:
                self.in_flight -= 1

    def close(self):
        self.facade._close_port(self)

class RosSubscriptionHandle:
    def __init__(self, port): self._port = port
    def get_nowait(self): return self._port.get_nowait()
    def take_latest(self): return self._port.take_latest()
    def status(self): return self._port.status()
    def close(self): self._port.close()

class RosPublisherHandle:
    def __init__(self, port): self._port = port
    def new_message(self): return self._port.new_message()
    def publish(self, message): return self._port.publish(message)
    def publish_stop(self, message): return self._port.publish(message, stop=True)
    def status(self): return self._port.status()
    def close(self): self._port.close()


_COMMAND_TERMINAL = frozenset(("succeeded", "aborted", "canceled", "rejected",
                               "unavailable", "expired", "unknown"))


class RosCommandOperation:
    """Pollable protocol evidence, never a claim of physical motion or stopping."""
    def __init__(self, port, *, goal_id=None, contract=None):
        self._port = port
        self.operation_id = uuid.uuid4().hex
        # B03: a controlled goal carries the goal_id derived from (parent_command_id,
        # segment_id); None keeps the legacy random id byte-for-byte unchanged.
        self.goal_id = goal_id or (uuid.uuid4().hex if port.declaration['direction'] == 'action' else None)
        self.contract = contract
        # B03 step 2: the parent authorization this controlled goal was validated
        # against. The legacy send_goal lane leaves it None and is untouched.
        self.authorization = None
        self.generation = port.generation
        self.binding_generation = port.binding_generation
        self.state = 'queued'
        self.accepted = None
        self.result_status = None
        self.reason = None
        self.cancel_state = None
        self.feedback_count = 0
        self.last_feedback_monotonic_ns = None
        self._feedback = self._result = self._goal_handle = None
        self._submitted_at = None
        self._stop_token = None
        self._cancel_token = None
        self._cancel_requested = False

    def snapshot(self):
        with self._port.lock:
            durable_outcome = None
            key = getattr(self, "_target_key", None)
            if key is not None:
                registry = self._port.facade.environment_manager.target_registry
                for ref in registry.snapshot_refs_cached(key[0]):
                    if (ref.segment_id, ref.goal_id) == key[1:] and not ref.requires_reconciliation:
                        durable_outcome = ref.outcome
                        break
            return dict(operation_id=self.operation_id, goal_id=self.goal_id, durable_outcome=durable_outcome,
                state=self.state, accepted=self.accepted, result_status=self.result_status,
                reason=self.reason, done=self.state in _COMMAND_TERMINAL,
                submitted=self._submitted_at is not None,
                environment_generation=self.generation, binding_generation=self.binding_generation,
                cancel_state=self.cancel_state, feedback_count=self.feedback_count,
                last_feedback_monotonic_ns=self.last_feedback_monotonic_ns,
                physical_stop_confirmed=False)

    def result(self):
        with self._port.lock:
            return self._result

    def take_feedback(self):
        with self._port.lock:
            result, self._feedback = self._feedback, None
            return result

    def take_stamped_feedback(self):
        with self._port.lock:
            value, self._feedback = self._feedback, None
            if value is not None:
                return {"feedback": value, "received_monotonic_ns": self.last_feedback_monotonic_ns}

    def cancel(self):
        return self._port.cancel_operation(self)


class _CommandPort(_Port):
    """Action/service clients share the framework lane and binding lifetime.

    Plugin calls enqueue bounded work. Only flush_one and native callbacks on the
    existing lane interact with ROS futures; no plugin callback runs on that lane.
    """
    def __init__(self, *args):
        super().__init__(*args)
        self.operations = {}
        self.server_ready = None

    def status(self):
        result = super().status()
        with self.lock:
            result.update(server_ready=self.server_ready,
                pending_commands=sum(op.state not in _COMMAND_TERMINAL for op in self.operations.values()),
                unresolved_commands=sum(op.state == 'unknown' for op in self.operations.values()))
        return result

    def new_message(self):
        with self.lock:
            if self.native is None or self.closed:
                raise RosUnavailableError(self.reason or self.state)
            return (self.message_type.Goal if self.declaration['direction'] == 'action'
                    else self.message_type.Request)()

    def _valid(self, op):
        return (not self.closed and self.native is not None and
                self.generation == op.generation and self.binding_generation == op.binding_generation and
                op.state not in _COMMAND_TERMINAL)

    def _finish(self, op, state, reason=None):
        op.state, op.reason = state, reason
        key = getattr(op, '_target_key', None)
        if key is not None:
            self.facade.environment_manager.target_registry.finish(
                key, op._target_source, state, reason, entered=op._submitted_at is not None)
        if key is None or state != 'unknown': op._goal_handle = None
        # An ambiguous write blocks further commands on this binding. Clearing a
        # runtime gate is not permission to retry a command of unknown outcome.
        if state != 'unknown':
            self.operations.pop(op.operation_id, None)

    def discard_queue(self):
        with self.lock:
            for item in self.queue:
                op = item.message[0]
                if op.state == 'queued':
                    self._finish(op, 'expired', 'queue_discarded_before_submission')
            super().discard_queue()

    def unavailable(self, reason='waiting_environment'):
        with self.lock:
            for op in list(self.operations.values()):
                if op.state not in _COMMAND_TERMINAL:
                    self._finish(op, 'expired' if op.state == 'queued' else 'unknown',
                                 'binding_revoked_before_submission' if op.state == 'queued' else 'binding_revoked')
                    if op.cancel_state in ('queued', 'requested'):
                        op.cancel_state = 'unknown'
            for op in self.operations.values():
                if getattr(op, '_target_key', None) is not None:
                    self.facade.environment_manager.target_registry.binding_revoked(
                        op._target_key, op._target_source, entered=op._submitted_at is not None)
            self.operations.clear()
            self.server_ready = None
            super().unavailable(reason)

    def submit(self, request):
        with self.lock:
            # B03 step 2: a port declared as controlled must never be reached through
            # the legacy entry, which carries no parent authorization. This refusal is
            # checked before admission so no queue counter or operation is touched;
            # ports that declare nothing (or ``enabled: False``) keep the exact PR7
            # behaviour, including services and topic publishers.
            controlled = self.declaration.get('controlled') or {}
            if controlled.get('enabled') is True:
                self.stats['rejected'] += 1
                return RosPublishResult('rejected', 'controlled_port_requires_controlled_goal')
            op = RosCommandOperation(self)
            self._admit_operation(op, request)
            return op

    def _admit_operation(self, op, request, *, already_owned=False):
        """Legacy submit() admission in its original order and error codes.

        Shared with submit_controlled() so the formal entry cannot bypass the
        runtime/environment gates. The caller holds self.lock. Returns the legacy
        failure reason, or None once the operation is queued.
        """
        manager = self.facade.environment_manager
        safety = self.declaration.get('safety_stop', False)
        token = manager.stop_permission(self.facade) if safety and manager else None
        if self.closed or self.native is None or not manager or (not manager.accepting and not token):
            self._finish(op, 'unavailable', 'environment_unavailable')
            return 'environment_unavailable'
        if not safety and self.declaration['requires_runtime_running'] and not manager.runtime_running():
            self.stats['rejected'] += 1
            self._finish(op, 'rejected', 'runtime_inactive')
            return 'runtime_inactive'
        cls = self.message_type.Goal if self.declaration['direction'] == 'action' else self.message_type.Request
        if not isinstance(request, cls):
            self.stats['rejected'] += 1
            self._finish(op, 'rejected', 'invalid_type')
            return 'invalid_type'
        if any(previous.state == 'unknown' for previous in self.operations.values()):
            self.stats['rejected'] += 1
            self._finish(op, 'rejected', 'previous_command_outcome_unknown')
            return 'previous_command_outcome_unknown'
        if len(self.operations) >= self.declaration['queue']['capacity']:
            self.stats['rejected'] += 1
            self._finish(op, 'rejected', 'command_capacity_reached')
            return 'command_capacity_reached'
        size = message_size(request, self.declaration['queue']['max_message_bytes'])
        if size > self.declaration['queue']['max_message_bytes']:
            self.stats['rejected'] += 1
            self.stats['oversized'] += 1
            self._finish(op, 'rejected', 'rejected_size')
            return 'rejected_size'
        # The caller may reuse its message after return; the queued command is
        # an owned snapshot and cannot silently change before transmission.
        owned = request if already_owned else copy.deepcopy(request)
        op._stop_token = token
        if not self._enqueue(RosReceivedMessage((op, owned), time.monotonic_ns(),
                self.generation, self.binding_generation, size, token)):
            self._finish(op, 'rejected', 'rejected_full')
            self.stats['rejected'] += 1
            return 'rejected_full'
        self.operations[op.operation_id] = op
        self.stats['tx_queued'] += 1
        return None

    def submit_controlled(self, request):
        """B03 §2 formal entry: validate the contract, persist intent, then queue.

        Every rejection is a CommandContractError; it is never downgraded to a
        RosPublishResult and never falls back to submit(). No native write can
        happen before validation passes (queueing is not transmission).
        """
        if not isinstance(request, ControlledGoalRequest):
            raise CommandContractError('invalid_contract_request', 'request',
                                       'send_controlled_goal requires a ControlledGoalRequest')
        if self.declaration['direction'] != 'action':
            raise CommandContractError('invalid_port_direction', 'port_id',
                                       'controlled goals require an action port')
        def binding_snapshot():
            return (self.generation, self.binding_generation,
                    self.resolved_topic or self.binding['topic'], self.binding['message_type'],
                    self.declaration['id'], self.facade.owner_id, self.message_type,
                    self.native, self.facade.command_contract, self.facade.closed)
        with self.lock:
            if self.closed or self.native is None or self.message_type is None:
                raise CommandContractError('port_not_bound', 'port_id',
                                           'controlled goals require a bound action endpoint')
            snapshot = binding_snapshot()
        # No port, dispatcher or lane lock spans the asynchronous journal wait.
        validated = validate_controlled_goal(
            request, port_id=snapshot[4], facade_owner_id=snapshot[5],
            generation=snapshot[0], endpoint_topic=snapshot[2], interface_type=snapshot[3],
            binding_generation=snapshot[1], expected_goal_type=getattr(snapshot[6], 'Goal', None),
            seams=snapshot[8])
        record = validated.record
        failure = None
        with self.lock:
            if self.closed or binding_snapshot() != snapshot or self.facade.closed:
                failure = CommandContractError('port_not_bound', 'port_id',
                                               'binding changed while persisting intent')
            else:
                store = snapshot[8].segment_store
                health = getattr(store, 'health', None)
                if health is not None and (health.blocked or health.faulted or health.closed):
                    failure = CommandContractError('segment_store_write_failed', 'segment_store',
                                                   'journal health blocks controlled admission')
                elif validated.already_recorded:
                    from .command_contract import _same_segment_identity
                    op = next((item for item in self.operations.values()
                               if item.contract is not None
                               and _same_segment_identity(item.contract, record)), None)
                    if op is None:
                        failure = CommandContractError('segment_reference_unavailable', 'segment_id',
                                                       'original goal ' + record.goal_id + ' exists without a reusable live operation')
                else:
                    registry = self.facade.environment_manager.target_registry
                    if registry.blocking_for(validated.authorization.resources):
                        failure = CommandContractError('submit_rejected:previous_target_requires_reconciliation',
                                                       'segment_id', 'historical target still requires reconciliation')
                    op = RosCommandOperation(self, goal_id=validated.goal_id, contract=record)
                    op.authorization = validated.authorization
                    op._segment_store = store
                    if failure is None:
                        try:
                            op._target_key, op._target_source = registry.register(
                                record, op, validated.authorization.resources, store,
                                self.declaration['execution_lane'])
                        except (RuntimeError, ValueError) as exc:
                            failure = CommandContractError('submit_rejected:target_registry_unavailable',
                                                           'segment_id', str(exc))
                    reason = (self._admit_operation(op, validated.owned_goal, already_owned=True)
                              if failure is None else None)
                    if reason is not None:
                        failure = CommandContractError('submit_rejected:' + reason, 'goal', reason)
            if failure is None:
                return ControlledGoalRef(
                    operation_id=op.operation_id, goal_id=validated.goal_id,
                    segment_id=record.segment_id, parent_command_id=record.parent_command_id,
                    state=op.state, already_recorded=validated.already_recorded, operation=op)
        # Compensation is audit, never proof of no movement. It is also lock-free.
        if not validated.already_recorded and hasattr(snapshot[8].segment_store, 'record_outcome'):
            snapshot[8].segment_store.record_outcome(
                parent_command_id=record.parent_command_id, segment_id=record.segment_id,
                outcome='unknown', reason=str(failure), expected_revision=0,
                at_monotonic_ns=time.monotonic_ns())
        raise failure

    def _expire_controlled_deadline(self, op):
        with self.lock:
            if op.state == 'queued' and op._submitted_at is None:
                retained = [item for item in self.queue if item.message[0] is not op]
                self.queue.clear()
                self.queue.extend(retained)
                self.queue_bytes = sum(item.size_bytes for item in retained)
                self._finish(op, 'expired', 'segment_deadline_expired_before_submission')
            elif op.state not in ('succeeded','aborted','canceled','rejected'):
                self._finish(op, 'unknown', 'segment_deadline_expired')
                self.facade.environment_manager.target_registry.request_cancel(op._target_key)

    def cancel_operation(self, op):
        with self.lock:
            if self.declaration['direction'] != 'action':
                return RosPublishResult('unsupported', 'service requests cannot be recalled')
            if not self._valid(op):
                if getattr(op, '_target_key', None) is not None:
                    self.facade.environment_manager.target_registry.request_cancel(op._target_key)
                    return RosPublishResult('queued', 'original target cancellation queued for recovery')
                return RosPublishResult('unavailable', op.reason or op.state)
            manager = self.facade.environment_manager
            token = manager.stop_permission(self.facade) if manager else None
            if op._cancel_requested:
                # An already queued cancellation may enter the quiesce hook
                # before its ACK arrives. Transfer the current stop permission
                # without issuing a second native cancellation.
                if op.cancel_state == 'queued' and token:
                    op._cancel_token = token
                return RosPublishResult('queued', 'cancel already requested')
            if op.state == 'queued':
                self._finish(op, 'canceled', 'canceled_before_submission')
                op.accepted = False
                op.cancel_state = 'accepted'
                # Remove the unsent goal immediately, preserving other requests.
                retained = [item for item in self.queue if item.message[0] is not op]
                self.queue.clear()
                self.queue.extend(retained)
                self.queue_bytes = sum(item.size_bytes for item in retained)
                return RosPublishResult('queued', 'goal removed before submission')
            if not manager or (not manager.accepting and not token):
                return RosPublishResult('unavailable', 'environment_unavailable')
            if getattr(op, '_target_key', None) is not None:
                op._cancel_commit = manager.target_registry.prepare_cancel(op._target_key)
            op._cancel_requested = True
            op._cancel_token = token
            op.cancel_state = 'queued'
            return RosPublishResult('queued')

    def _authorized(self, token, safety=False):
        manager = self.facade.environment_manager
        if not manager:
            return False
        if token:
            return manager.stop_token_valid(token, self.facade.owner_id)
        if not manager.accepting:
            return False
        return safety or not self.declaration['requires_runtime_running'] or manager.runtime_running()

    def flush_one(self):
        # Called on the same framework lane as subscriptions/publishers.
        with self.lock:
            if self.closed or self.native is None:
                self.discard_queue()
                return
            now = time.monotonic()
            for op in list(self.operations.values()):
                if not self._valid(op):
                    continue
                if op._submitted_at is not None and now - op._submitted_at >= self.declaration['response_timeout_sec']:
                    self._finish(op, 'unknown', 'response_timeout')
                    if op.cancel_state in ('queued', 'requested'):
                        op.cancel_state = 'unknown'
                    continue
                if op._cancel_requested and op.cancel_state == 'queued' and op._goal_handle is not None:
                    commit = getattr(op, '_cancel_commit', None)
                    if commit is not None:
                        if not commit.done():
                            continue
                        try:
                            commit.result()  # already done; no SQL wait on this lane
                        except Exception as exc:
                            op.cancel_state = 'unknown'
                            op.reason = 'cancel_intent_write_failed: ' + str(exc)
                            self.stats['error_count'] += 1
                            continue
                    if not self._authorized(op._cancel_token, safety=True):
                        op.cancel_state = 'rejected'
                        op.reason = 'cancel_permission_expired'
                        continue
                    try:
                        future = op._goal_handle.cancel_goal_async()
                        op.cancel_state = 'requested'
                        if getattr(op, '_target_key', None) is not None:
                            self.facade.environment_manager.target_registry.watch(
                                op._target_key, op._target_source, 'cancel', future)
                        future.add_done_callback(lambda f, o=op: self._cancel_done(o, f))
                    except Exception as exc:
                        op.cancel_state = 'unknown'
                        op.reason = 'cancel_send_failed: ' + str(exc)
                        self.stats['error_count'] += 1
            if not self.queue:
                return
            item = self._pop()
            op, request = item.message
            if not self._valid(op):
                return
            if any(previous.state == 'unknown' for previous in self.operations.values()):
                self._finish(op, 'rejected', 'previous_command_outcome_unknown')
                self.stats['rejected'] += 1
                return
            if self.expired(item):
                self._finish(op, 'expired', 'queue_age_exceeded')
                self.stats['expired'] += 1
                return
            if not self._authorized(op._stop_token, safety=self.declaration.get('safety_stop', False)):
                self._finish(op, 'rejected', 'runtime_or_environment_inactive')
                self.stats['rejected'] += 1
                return
            self.in_flight += 1
            try:
                ready = self.native.server_is_ready() if self.declaration['direction'] == 'action' else self.native.service_is_ready()
                self.server_ready = bool(ready)
                if not ready:
                    self._finish(op, 'unavailable', 'server_not_ready')
                    return
                if op.contract is not None:
                    # B03 step 2: the send guard is the last step before the native
                    # call. ``execute_send`` re-checks the authorization against live
                    # dispatcher state and performs the send inside one critical
                    # section, so a cancel or revoke that lands after readiness but
                    # before the write yields zero new goals. The state transitions and
                    # counters below live inside ``_send`` on purpose: they must not be
                    # observable before the guard has actually permitted the send.
                    # The legacy lane (``contract is None``) never enters this branch.
                    guard = self.facade.command_contract.send_guard
                    if guard is None:
                        self._finish(op, 'rejected', 'send_permit_unwired')
                        self.stats['rejected'] += 1
                        return
                    facts = ControlledSendFacts(
                        authorization=op.authorization,
                        port_id=self.declaration['id'],
                        facade_owner_id=self.facade.owner_id,
                        endpoint_topic=self.resolved_topic or self.binding['topic'],
                        interface_type=self.binding['message_type'],
                        environment_generation=self.generation,
                        binding_generation=self.binding_generation,
                        deadline_monotonic_ns=op.contract.deadline_monotonic_ns,
                        deadline_session_id=op.contract.deadline_session_id)

                    def _send(o=op, payload=request):
                        # Called inside the final parent send guard. Cached health only;
                        # no database access or Future wait under dispatcher/port locks.
                        health = getattr(getattr(o, '_segment_store', None), 'health', None)
                        if health is not None and (health.blocked or health.faulted or health.closed):
                            raise SendPermitRejected('segment_store_write_failed', 'journal fault before native send')
                        registry = self.facade.environment_manager.target_registry
                        if registry.blocking_for_cached(o.authorization.resources):
                            raise SendPermitRejected('previous_target_requires_reconciliation',
                                                     'historical target blocks this resource')
                        from .ros2.interfaces import goal_uuid_message
                        o.state = 'submitted'
                        o._submitted_at = time.monotonic()
                        sending = self.native.send_goal_async(
                            payload, goal_uuid=goal_uuid_message(o.goal_id),
                            feedback_callback=lambda msg, target=o: self._receive_feedback(target, msg))
                        self.stats['tx_published'] += 1
                        self.last_message_at = time.time()
                        return sending

                    try:
                        future = guard.execute_send(facts, _send)
                    except SendPermitRejected:
                        # ``SendPermitRejected`` is the guard's *claim* that it refused
                        # before calling ``_send``; the exception type alone is not
                        # evidence. A native error raised from inside ``_send`` (or a
                        # guard that violates its own protocol) can surface the same
                        # type after the write was entered, and classifying that as a
                        # confirmed refusal would drop the unknown barrier and let the
                        # caller retry a goal that may already be on the wire. The
                        # only honest evidence is the stamp ``_send`` writes before the
                        # native call, so it decides the terminal state here.
                        if op._submitted_at is not None:
                            self.stats['error_count'] += 1
                            self._finish(op, 'unknown',
                                         'send_permit_revoked_after_submission')
                        else:
                            self._finish(op, 'rejected', 'send_permit_revoked')
                            self.stats['rejected'] += 1
                        return
                    # Any other exception from the guard is *not* proof that nothing
                    # was sent; it falls through to the existing ``send_failed`` →
                    # ``unknown`` handling, which blocks this binding from retrying.
                    if getattr(op, '_target_key', None) is not None:
                        self.facade.environment_manager.target_registry.submitted(
                            op._target_key, op._target_source, future)
                    future.add_done_callback(lambda f, o=op: self._goal_done(o, f))
                    return
                op.state = 'submitted'
                op._submitted_at = now
                if self.declaration['direction'] == 'action':
                    from .ros2.interfaces import goal_uuid_message
                    future = self.native.send_goal_async(request,
                        goal_uuid=goal_uuid_message(op.goal_id),
                        feedback_callback=lambda msg, o=op: self._receive_feedback(o, msg))
                    future.add_done_callback(lambda f, o=op: self._goal_done(o, f))
                else:
                    future = self.native.call_async(request)
                    future.add_done_callback(lambda f, o=op: self._service_done(o, f))
                self.stats['tx_published'] += 1
                self.last_message_at = time.time()
            except Exception as exc:
                self.stats['error_count'] += 1
                self._finish(op, 'unknown', 'send_failed: ' + str(exc))
            finally:
                self.in_flight -= 1

    def _goal_done(self, op, future):
        with self.lock:
            if not self._valid(op):
                return
            try:
                handle = future.result()
                if bytes(handle.goal_id.uuid).hex() != op.goal_id:
                    self._finish(op, 'unknown', 'goal_ack_identity_mismatch')
                    return
                op.accepted = bool(handle.accepted)
                if not handle.accepted:
                    self._finish(op, 'rejected', 'goal_rejected_by_server')
                    return
                op._goal_handle = handle
                op.state = 'accepted'
                result_future = handle.get_result_async()
                if getattr(op, '_target_key', None) is not None:
                    self.facade.environment_manager.target_registry.observe_ack(
                        op._target_key, op._target_source, handle, result_future)
                result_future.add_done_callback(lambda f: self._result_done(op, f))
            except Exception as exc:
                self._finish(op, 'unknown', 'goal_ack_failed: ' + str(exc))

    def _receive_feedback(self, op, packet):
        with self.lock:
            if not self._valid(op):
                return
            value = packet.feedback
            if message_size(value, self.declaration['queue']['max_message_bytes']) > self.declaration['queue']['max_message_bytes']:
                self.stats['oversized'] += 1
                return
            op._feedback = value
            op.feedback_count += 1
            op.last_feedback_monotonic_ns = time.monotonic_ns()

    def _result_done(self, op, future):
        with self.lock:
            if not self._valid(op):
                return
            try:
                response = future.result()
                op.result_status = int(response.status)
                op._result = response.result
                state = {4: 'succeeded', 5: 'canceled', 6: 'aborted'}.get(op.result_status, 'unknown')
                self._finish(op, state, None if state != 'unknown' else 'unexpected_result_status')
            except Exception as exc:
                self._finish(op, 'unknown', 'result_failed: ' + str(exc))

    def _cancel_done(self, op, future):
        with self.lock:
            if not self._valid(op):
                return
            try:
                response = future.result()
                # Cancel acceptance is not a terminal result or physical stop.
                matches = any(bytes(item.goal_id.uuid).hex() == op.goal_id for item in response.goals_canceling)
                op.cancel_state = 'accepted' if response.return_code == 0 and matches else 'rejected'
            except Exception as exc:
                op.cancel_state = 'unknown'
                op.reason = 'cancel_response_failed: ' + str(exc)

    def _service_done(self, op, future):
        with self.lock:
            if not self._valid(op):
                return
            try:
                op._result = future.result()
                self._finish(op, 'succeeded')
            except Exception as exc:
                self._finish(op, 'unknown', 'service_response_failed: ' + str(exc))


class RosActionClientHandle:
    def __init__(self, port): self._port = port
    def new_goal(self): return self._port.new_message()
    def send_goal(self, goal):
        """LEGACY PR7 capability — not the formal B03 contract."""
        return self._port.submit(goal)
    def send_controlled_goal(self, request): return self._port.submit_controlled(request)
    def status(self): return self._port.status()
    def close(self): self._port.close()


class RosServiceClientHandle:
    def __init__(self, port): self._port = port
    def new_request(self): return self._port.new_message()
    def call(self, request): return self._port.submit(request)
    def status(self): return self._port.status()
    def close(self): self._port.close()


class PluginRosFacade:
    def __init__(self, *, plugin_id, topic_bus=None, environment_manager=None, ports=None, bindings=None,
                 command_contract=None):
        self.plugin_id = plugin_id
        self.owner_id = uuid.uuid4().hex
        self.environment_manager = environment_manager
        # B03 §2.5: default seams are all-empty, so every controlled send is refused.
        self.command_contract = command_contract or CommandContractSeams()
        self.declarations = parse_ports({"ports": ports or []})
        self.bindings_config = normalize_bindings(self.declarations, bindings)
        self._handles = {}
        self._lock = threading.RLock()
        # Per declared port id, the last binding incarnation handed out. It lives on the
        # facade (not the port) so a closed port whose handle was removed cannot restart
        # its numbering and replay a scope an old authorization already holds. See
        # ``_Port.renew_binding_generation``; no lock, because the only writer is that
        # method under the owning port's lock.
        self._binding_counts = {}
        self.closed = False
        self.actor = None
        self._hook_local = threading.local()
        if environment_manager: environment_manager.register_owner(self)

    def _handle(self, port_id, direction):
        manager = self.environment_manager
        # Serialize creation/reconfiguration against an environment transition.
        with (manager.resources_lock if manager else self._lock):
            with self._lock:
                if self.closed: raise RosUnavailableError("plugin owner is closed")
                port = next((p for p in self.declarations if p["id"] == port_id), None)
                if port is None: raise RosBindingError(f"undeclared ROS port: {port_id}")
                if port["direction"] != direction: raise RosBindingError(f"{port_id}: incorrect direction")
                existing = self._handles.get(port_id)
                if existing: return existing
                port_class = _CommandPort if direction in ('action', 'service') else _Port
                endpoint = port_class(self, port, self.bindings_config[port_id])
                handle = {'subscribe': RosSubscriptionHandle, 'publish': RosPublisherHandle,
                          'action': RosActionClientHandle, 'service': RosServiceClientHandle}[direction](endpoint)
                self._handles[port_id] = handle
            if manager: manager.attach_port(endpoint)
            return handle

    def subscribe(self, port_id): return self._handle(port_id, "subscribe")
    def publisher(self, port_id): return self._handle(port_id, "publish")
    def action_client(self, port_id): return self._handle(port_id, "action")
    def service_client(self, port_id): return self._handle(port_id, "service")
    def ports(self):
        with self._lock: return [h._port for h in self._handles.values()]
    def status(self): return {"owner_id": self.owner_id, "closed": self.closed, "endpoints": [p.status() for p in self.ports()]}

    def reconfigure(self, bindings):
        config = normalize_bindings(self.declarations, bindings)
        manager = self.environment_manager
        with (manager.resources_lock if manager else self._lock):
            self.validate_reconfigure(config)
            for port in self.ports():
                new = config[port.declaration["id"]]
                if new == port.binding: continue
                if manager: manager.detach_port(port)
                port.unavailable()
                port.binding = copy.deepcopy(new)
                if manager: manager.attach_port(port)
            self.bindings_config = config

    def validate_reconfigure(self, config):
        manager = self.environment_manager
        if manager is None:
            return
        from .models import EnvironmentBusyError
        if manager.snapshot()['phase'] in ('starting', 'stopping'):
            raise EnvironmentBusyError('environment switch is in progress')
        if manager.runtime_running() and any(p.declaration['requires_runtime_running'] and
                p.native is not None and config[p.declaration['id']] != p.binding for p in self.ports()):
            raise EnvironmentBusyError('stop the ROS control task before changing its binding')

    def _close_port(self, port):
        manager = self.environment_manager
        with (manager.resources_lock if manager else self._lock):
            if manager: manager.detach_port(port)
            with port.lock:
                port.closed = True
                port.unavailable()
            with self._lock:
                self._handles.pop(port.declaration["id"], None)

    def close(self):
        if self.closed: return
        self.closed = True
        errors = []
        for port in self.ports():
            try:
                self._close_port(port)
            except Exception as exc:
                errors.append(str(exc))
        if not errors and self.environment_manager:
            self.environment_manager.unregister_owner(self)
        if errors:
            self.closed = False
            raise RosUnavailableError('; '.join(errors))
