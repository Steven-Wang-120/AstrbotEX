"""Ordered primitive binding on EX's existing backend and control workers.

No ROS executor, hardware writer, physical-success evaluator or replay queue.
The ingress receipt log remains the durable duplicate-request authority.
"""
from __future__ import annotations

import copy
import uuid

from astrbot_ex.worldstate.outcomes import binding_scope

from astrbot_ex.core.actions.models import TERMINAL_STATUSES


class PrimitivePipeline:
    def __init__(self, service, provider, owner_id, *, text_input=False):
        self.service, self.provider = service, provider
        self.owner_id = owner_id
        self.text_input = text_input
        self.catalog = None if text_input else provider.catalog
        self.batch = None
        self.epoch = None
        self.backend = None
        self.index = 0
        self.phase = 'idle'
        self.reason = ''
        self.steps = []
        self.goal_id = None
        self.goal_revision = None
        self.owned_goals = set()
        self.binding = None
        self.remaining_actions = []
        self.action_index = 0
        self.action_count = 0
        self.instruction_received_ns = None
        self.planning_deadline_ns = None

    @property
    def active(self):
        return self.phase in {'binding', 'ready', 'submitting', 'running', 'next'}

    def begin(self, batch):
        # Called with the service condition held, after ordinary ingress checks.
        if self.batch is not None:
            history = self.service._batch_history
            history[self.batch.batch_id, self.batch.plan_id] = self.status()
            if len(history) > 32:
                del history[next(iter(history))]
        self.batch, self.epoch, self.backend = batch, self.service.config_revision, self.service.backend
        self.index, self.phase, self.reason = 0, 'binding', ''
        self.instruction_received_ns = self.service._clock()
        self.planning_deadline_ns = self.instruction_received_ns + 60_000_000_000
        self.steps, self.binding = [], None
        self.remaining_actions, self.action_index, self.action_count = [], 0, 0
        self.goal_id, self.goal_revision = None, None
        self.owned_goals.clear()

    def owns(self, goal):
        return goal is not None and goal.payload()['goal_id'] in self.owned_goals

    @property
    def bound_owner(self):
        return self.binding["owner"] if self.text_input else self.owner_id

    def cancel(self, reason):
        if self.active:
            self.phase, self.reason = 'canceled', reason
            self.remaining_actions.clear()
            for row in self.service._rows:
                if json_command(row).get('goal_id') == self.goal_id:
                    if self.steps:
                        self.steps[-1].update(command_id=row.command_id, state=row.status,
                                              result=copy.deepcopy(row.details))
                    if row.status in {'rejected', 'failed', 'unknown', 'timed_out'}:
                        self.phase = row.status
            self.service._primitive_request = None

    def _expire_planning(self):
        if (self.active and self.phase != "running" and self.planning_deadline_ns is not None
                and self.service._clock() >= self.planning_deadline_ns):
            segment = self.batch.segments[self.index]
            self.cancel("step_planning_timeout")
            self.phase, self.reason = "timed_out", "step_planning_timeout"
            self.steps.append({"segment_id": segment.segment_id, "ordinal": segment.ordinal,
                               "state": self.phase, "reason": self.reason})
            self.service._condition.notify_all()
            return True
        return False

    def _current(self, batch_id, index):
        self._expire_planning()
        return (self.active and self.batch is not None and self.batch.batch_id == batch_id
                and self.index == index and self.epoch == self.service.config_revision
                and self.backend is self.service.backend and not self.service._closed)

    def bind_round(self, batch_id, index):
        # This method runs only on DecisionService's existing backend worker.
        with self.service._condition:
            if not self._current(batch_id, index):
                return None
            batch = self.batch
            segment = batch.segments[index]
            started = self.service._clock()
            goals = frozenset((step["goal_id"], step["goal_revision"]) for step in self.steps
                              if "goal_id" in step and "goal_revision" in step)
        try:
            if self.text_input:
                token = binding_scope.set((batch.ex_session, batch.plan_id, goals))
                try:
                    bound = self.provider.bind_text(self.backend, segment.text, has_following=index + 1 < len(batch.segments))
                finally:
                    binding_scope.reset(token)
            else:
                bound = self.provider.bind_structured(segment.structured_action)
            if not isinstance(bound, dict) or not isinstance(bound.get("state"), str):
                raise ValueError("invalid_structured_binding")
            if bound["state"] == "ready":
                if self.text_input:
                    if not bound.get("actions"):
                        raise ValueError("invalid_text_binding")
                elif not isinstance(bound.get("action_id"), str):
                    raise ValueError("invalid_structured_binding")
            bound = copy.deepcopy(bound)
        except Exception as exc:
            with self.service._condition:
                if self._current(batch_id, index):
                    self.phase = 'rejected' if isinstance(exc, ValueError) else 'failed'
                    self.reason = getattr(exc, 'code', str(exc)[:128] if isinstance(exc, ValueError) else type(exc).__name__)
                    self.steps.append({'segment_id': segment.segment_id, 'ordinal': segment.ordinal,
                                       'state': self.phase, 'reason': self.reason, 'binding_started_ns': started,
                                       'binding_completed_ns': self.service._clock()})
            raise
        with self.service._condition:
            if not self._current(batch_id, index):
                return None
            if self.text_input and bound["state"] == "ready":
                self.binding, *self.remaining_actions = bound["actions"]
                self.action_index, self.action_count = 0, len(bound["actions"])
            else:
                self.binding = bound
            self.phase = 'ready'
            self._record_binding(segment, started)
            self.service._condition.notify_all()
        return bound

    def _record_binding(self, segment, started):
        row = {'segment_id': segment.segment_id, 'ordinal': segment.ordinal,
               'state': 'bound', 'binding': copy.deepcopy(self.binding), 'binding_started_ns': started,
               'binding_completed_ns': self.service._clock()}
        if self.text_input and self.binding['state'] == 'ready':
            row.update(action_index=self.action_index, action_count=self.action_count)
        self.steps.append(row)

    def _advance_action(self):
        self.planning_deadline_ns = self.service._clock() + 60_000_000_000
        self.action_index += 1
        self.binding = self.remaining_actions.pop(0)
        self.goal_id = self.goal_revision = None
        self._record_binding(self.batch.segments[self.index], self.steps[-1]['binding_started_ns'])
        self.phase = 'ready'

    def tick(self):
        # Only the control worker submits Goals; HTTP callbacks only fill fields.
        service = self.service
        with service._condition:
            if not self.active or self._expire_planning():
                return
            if self.epoch != service.config_revision or self.backend is not service.backend:
                self.cancel('configuration_changed')
                return
            if service.recovery.pending is not None and self.owns(service.recovery.pending.goal):
                return  # Preserve this batch, step and suffix until the stop is resolved.
            if service.goals.phase == 'blocked':
                self.phase, self.reason = 'unknown', service.goals.reason
                return
            if self.phase == 'running':
                for row in service._rows:
                    command = json_command(row)
                    if command.get('goal_id') != self.goal_id or row.command_id in service.recovery.handled:
                        continue
                    self.steps[-1].update(command_id=row.command_id, state=str(row.status),
                                          result=copy.deepcopy(row.details))
                    if row.status in {'rejected', 'failed', 'unknown', 'timed_out'}:
                        return  # DecisionService reviews the committed failure before advancing.
                    if row.status == 'canceled':
                        self.phase, self.reason = str(row.status), getattr(self.provider, "failure_prefix", "command_") + str(row.status)
                        return
                return  # Existing completion hook retires the Goal before next.
            if self.phase == 'next':
                if (service._instruction_running is None and service._backend_input is None
                        and service._backend_result is None and service._live_snapshot is None
                        and service._primitive_request is None and service._primitive_running is None):
                    service._primitive_request = (self.batch.batch_id, self.index)
                    self.phase = 'binding'
                    service._condition.notify_all()
                return
            if self.phase != 'ready':
                return
            if self.binding['state'] != 'ready':
                self.phase = 'needs_input'
                self.reason = self.binding['reason'] or 'missing_fields'
                self.steps[-1]['state'] = self.phase
                return
            if service.mode != 'execute' or service.actions.control_mode != 'decision':
                if self.text_input:
                    while self.remaining_actions:
                        self._advance_action()
                self.phase, self.reason = 'bound', 'execution_disabled'
                return
            batch_id, index = self.batch.batch_id, self.index
            gate_epoch = service.goals.gate_epoch
            binding = self.binding
            segment = self.batch.segments[index]
            self.phase = 'submitting'
        if self.text_input and binding["dispatch_only"]:
            self._publish_terminal_topic(batch_id, index, gate_epoch, binding)
            return
        # Plugin workers may publish observations while holding their own lock.
        # Resolve the target without the service lock, then recheck the batch.
        try:
            params = self.provider.execution_params(binding)
        except Exception as exc:
            with service._condition:
                if self._current(batch_id, index) and self.phase == 'submitting':
                    self.phase, self.reason = 'rejected', getattr(exc, 'code', str(exc))
                    self.steps[-1].update(state='rejected', reason=self.reason)
            return
        with service._condition:
            if not self._current(batch_id, index) or self.phase != 'submitting':
                return
            try:
                self.goal_id = 'primitive-' + uuid.uuid4().hex
                self.owned_goals.add(self.goal_id)
                action = self.binding['action_id']
                receipt = service._submit_goal({
                    'schema_version': 1, 'request_id': 'primitive-' + uuid.uuid4().hex,
                    'ex_session': self.batch.ex_session, 'task_id': self.batch.plan_id,
                    'step_id': segment.segment_id, 'goal_id': self.goal_id,
                    'goal_text_en': ('Execute this validated action once.' if self.text_input else
                                     'Execute this one bound primitive once: ' + segment.text),
                    'allowed_actions': [action], 'parameters': {action: params},
                    'completion': {'required_success_actions': [action]},
                    'lease_ms': 60000, 'expected_revision': service.goals.revision,
                }, pipeline=self)
                self.goal_revision = receipt['revision']
                self.steps[-1].update(state='submitted', goal_id=self.goal_id,
                                      goal_revision=self.goal_revision, execution_params=params,
                                      receipt=receipt)
                self.phase = 'running'
            except Exception as exc:
                self.phase, self.reason = 'rejected', getattr(exc, 'code', str(exc))
                self.steps[-1].update(state='rejected', reason=self.reason)

    def _publish_terminal_topic(self, batch_id, index, gate_epoch, binding):
        service = self.service
        dispatcher = service.actions.dispatcher
        try:
            commit = self.provider.prepare_terminal_topic(binding)
            with service._condition, service.goals._lock, dispatcher._lock:
                if not self._current(batch_id, index) or self.phase != 'submitting':
                    return
                if (service.mode != 'execute' or service.actions.control_mode != 'decision'
                        or self.batch.ex_session != service.goals.ex_session or service.goals.phase != 'idle'
                        or gate_epoch != service.goals.gate_epoch or service._stop_pending
                        or dispatcher._gate or dispatcher.blocked
                        or any(row.held_resources or row.status not in TERMINAL_STATUSES for row in service._rows)):
                    raise RuntimeError("legacy_action_gate_closed")
                deliver = commit()
                self.phase, self.reason = 'published', 'legacy_action_completion_unconfirmed'
                self.steps[-1].update(state='published', reason=self.reason, result_scope='publication', publication_completed=True, published_ns=service._clock())
        except Exception as exc:
            with service._condition:
                if self._current(batch_id, index) and self.phase == 'submitting':
                    self.phase, self.reason = 'rejected', getattr(exc, 'code', str(exc))
                    self.steps[-1].update(state='rejected', reason=self.reason)
            return
        try:
            deliver()
        except Exception:
            # The publication has committed. A subscriber error must never retry it.
            with service._condition:
                if self.batch.batch_id == batch_id and self.phase == 'published':
                    self.steps[-1]['subscriber_error'] = True

    def complete(self, goal, epoch, summary):
        """Consume the existing lower-result completion; no success evaluator."""
        service = self.service
        with service._condition:
            if not self.owns(goal) or not service.goals.finish_stopped(goal, epoch):
                return False
            commands = []
            for row in service._rows:
                if json_command(row).get('goal_id') == goal.payload()['goal_id']:
                    commands.append({'command_id': row.command_id, 'status': str(row.status),
                                     'details': copy.deepcopy(row.details)})
            step = next((s for s in self.steps if s.get('goal_id') == goal.payload()['goal_id']), None)
            if step is not None:
                step.update(state=summary['status'], commands=commands, completed_ns=service._clock(),
                            result_scope=getattr(self.provider, "result_scope", "action"), task_success_verified=False)
            if not self.active:
                return True
            if summary['status'] != 'succeeded':
                self.phase, self.reason = summary['status'], summary.get('reason_code', '')
            elif self.remaining_actions:
                self._advance_action()
            elif self.index + 1 == len(self.batch.segments):
                self.phase, self.reason = 'completed', ''
            else:
                self.planning_deadline_ns = self.service._clock() + 60_000_000_000
                self.index += 1
                self.binding = None
                self.goal_id = self.goal_revision = None
                self.action_index = self.action_count = 0
                self.phase = 'next'
            service._condition.notify_all()
            return True

    def status(self):
        with self.service._lock:
            return {**getattr(self.provider, "status_fields", {}), 'owner': self.owner_id,
                    'phase': self.phase, 'reason': self.reason,
                    'batch_id': self.batch.batch_id if self.batch else None,
                    'instruction_received_ns': self.instruction_received_ns,
                    'plan_id': self.batch.plan_id if self.batch else None,
                    'task_success_verified': False,
                    'steps': copy.deepcopy(self.steps)}


def json_command(row):
    import json
    return json.loads(row.canonical_command)['command']
