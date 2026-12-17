from __future__ import annotations
import copy
import json
import threading
import time
import uuid
import weakref
import os
from concurrent.futures import TimeoutError as FutureTimeoutError
from pathlib import Path
from typing import Any
from .contracts import environment_config
from .models import ENVIRONMENT_MODES, EnvironmentBusyError, EnvironmentRevisionConflict, EnvironmentSnapshot
from .normal import NormalEnvironmentAdapter
from .ros2.adapter import Ros2EnvironmentAdapter


class _SubscriptionMirror:
    """Borrow a plugin's latest sample, or own a subscription while none matches."""

    def __init__(self, manager, message_type, topic):
        self._manager = manager
        self._message_type = message_type
        self._topic = topic
        self._port = self._facade = self._handle = None
        self._closed = False

    def _release(self):
        if self._port is not None:
            with self._port.lock:
                self._port.mirrors -= 1
                if not self._port.mirrors:
                    self._port.mirrored_sample = None
            self._port = None
        if self._facade is not None:
            self._facade.close()
            self._facade = self._handle = None

    def _bind(self):
        from .plugin_api import PluginRosFacade

        port = self._manager._mirror_source(self._message_type, self._topic)
        if port is self._port and (port is not None or self._facade and not self._facade.closed):
            return
        self._release()
        if port is not None:
            with port.lock:
                port.mirrors += 1
            self._port = port
            return
        declaration = dict(id="input", direction="subscribe", message_types=[self._message_type],
                           default_topic=self._topic)
        facade = PluginRosFacade(plugin_id="worldstate_inputs", environment_manager=self._manager,
                                 ports=[declaration])
        try:
            self._handle = facade.subscribe("input")
        except Exception:
            facade.close()
            raise
        self._facade = facade

    def read(self):
        # Recheck after plugin unload, topic rebinding and environment changes.
        with self._manager.resources_lock:
            if self._closed or self._manager._closed:
                raise EnvironmentBusyError("subscription mirror is closed")
            self._bind()
            if self._port is not None:
                with self._port.lock:
                    return self._port.mirrored_sample, self._port.status()
            return self._handle.take_latest(), self._handle.status()

    def close(self):
        with self._manager.resources_lock:
            self._closed = True
            self._release()


class EnvironmentManager:
    """Serializes external resources; the supplied TopicBus is never mutated."""
    def __init__(self, *, data_root, event_bus, topic_bus, adapter_factory=None):
        self.data_root = Path(data_root)
        self.config_path = self.data_root / "profiles/default/environments.json"
        self.event_bus, self.topic_bus = event_bus, topic_bus
        self._adapter_factory = adapter_factory or self._default_adapter
        self._lock = threading.RLock()
        self.resources_lock = threading.RLock()
        from .target_registry import TargetRegistry
        self.target_registry = TargetRegistry(self)
        self.recovery = None
        self._handle_recovery_transports = {}
        self._owners = {}
        self._operations = {}
        self._worker = None
        self._closed = False
        self.accepting = False
        self.runtime_running = lambda: False
        self._diagnostics = None
        self._diagnostics_activity_lock = threading.Lock()
        self._diagnostics_event_running = None
        self._diagnostics_activity_epoch = 0
        self._diagnostics_port_epochs = weakref.WeakKeyDictionary()
        self._diagnostics_unsubscribe = None
        self._diagnostics_clock = time.monotonic_ns
        self._diagnostics_closing = False
        self.action_service = None
        self.decision_service = None
        self.quiesce_timeout = 3.0
        self._stop_token = None
        self._stop_owners = set()
        self._stop_deadline = 0.0
        self._stop_errors = []
        self._config = self._load_config()
        self._adapter = NormalEnvironmentAdapter()
        self._adapter.start()
        self._snapshot = EnvironmentSnapshot(1, uuid.uuid4().hex, 1, "normal", "normal", "idle", "ok", 1, None, None)

    def configure_controlled_recovery(self, store, ledger, dispatcher):
        """Trusted framework candidate wiring; never exposed in plugin/wire APIs."""
        from .recovery import RecoveryCoordinator
        from ..actions.snapshots import terminal_snapshot_reader
        if self.recovery is not None:
            if self.recovery.store is not store or self.recovery.ledger is not ledger:
                raise EnvironmentBusyError('cannot discard an existing original-target recovery context')
            return self.recovery
        dispatcher._segment_store = store
        dispatcher._terminal_target_provider=self.target_registry.snapshot_refs_cached
        self.recovery = RecoveryCoordinator(
            self.target_registry, store, ledger, transport_provider=self._recovery_transport,
            close_motion_gate=lambda:dispatcher.set_gate(False),
            report_parent_deadline=dispatcher._framework_segment_deadline,
            snapshot_reader=terminal_snapshot_reader(ledger))
        return self.recovery

    def _recovery_transport(self, record, *, lane=None):
        from .recovery import RecoveryTransportView
        from .ros2.recovery_transport import ExistingGoalRecoveryTransport
        if lane is not None and lane != self.target_registry.recovery_lane(record): return None
        live = self.target_registry.live_handle(record, lane=lane)
        key = self.target_registry.key(record)
        old = self._handle_recovery_transports.get(key)
        if live is not None:
            handle, source = live
            if old is not None and old.handle is handle and old.view.ready:
                return old
            view = RecoveryTransportView('handle-' + str(id(source)), self._snapshot.session_id,
                                         record.environment_generation, record.binding_generation,
                                         record.endpoint_topic, record.interface_type, True)
            transport = ExistingGoalRecoveryTransport(handle, view, record.goal_id)
            self._handle_recovery_transports[key] = transport
            return transport
        if old is not None:
            old.close()
            self._handle_recovery_transports.pop(key, None)
        if lane not in (None, 'sensor'): return None
        prepare = getattr(self._adapter, 'prepare_recovery_transport', None)
        return prepare(record) if prepare is not None else None

    @staticmethod
    def _default_adapter(mode, config):
        return Ros2EnvironmentAdapter(config) if mode == "ros2" else NormalEnvironmentAdapter()

    @staticmethod
    def _default_config():
        return {"schema_version": 1, "selected_mode": "normal", "ros2": environment_config({})}

    def _load_config(self):
        config = self._default_config()
        try:
            raw = json.loads(self.config_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict): return config
            config["ros2"] = environment_config(raw.get("ros2", {}))
            if raw.get("selected_mode") in ENVIRONMENT_MODES: config["selected_mode"] = raw["selected_mode"]
        except (OSError, ValueError, TypeError):
            pass
        return config

    def _save_config(self, config):
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.config_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.config_path)

    def snapshot(self):
        with self._lock: return self._snapshot.to_dict()

    def status(self):
        with self._lock:
            snapshot = self._snapshot.to_dict()
            adapter = self._adapter
            config = copy.deepcopy(self._config)
            operations = copy.deepcopy(list(self._operations.values())[-10:])
        active = adapter.status()
        if snapshot['active_mode'] == 'ros2' and snapshot['phase'] == 'idle':
            snapshot['health'] = active.get('health', 'unknown')
        probe = Ros2EnvironmentAdapter.probe()
        effective, locked = self._effective_config(config['ros2'])
        return {"ok": True, "environment": snapshot, "config": config, "operations": operations,
                "effective_config": copy.deepcopy(getattr(adapter, 'config', effective)), "locked_config": locked,
                "active_adapter": active,
                "adapters": {
                    "normal": {"mode": "normal", "label": "普通环境", "available": True, "active": snapshot["active_mode"] == "normal", "health": "ok"},
                    "ros2": {**probe, "mode": "ros2", "label": "ROS 2", "active": snapshot["active_mode"] == "ros2"}
                }}

    def _effective_config(self, config):
        locked = {}
        for field, variable in (('domain_id', 'ROS_DOMAIN_ID'), ('namespace', 'ASTRBOTEX_ROS_NAMESPACE'),
                                ('node_name', 'ASTRBOTEX_ROS_NODE_NAME')):
            value = os.getenv(variable)
            if value:
                locked[field] = {'source': variable, 'value': int(value) if field == 'domain_id' else value}
        effective = environment_config({**config, **{key: item['value'] for key, item in locked.items()}})
        return effective, locked

    def start_diagnostics(self, *, clock_ns=time.monotonic_ns, tick_sec=1.0, preflight_collector=None):
        from ..diagnostics.service import DiagnosticsService
        with self._lock:
            if self._closed or self._diagnostics_closing:
                raise EnvironmentBusyError("environment manager is closing")
            if self._diagnostics is not None:
                return self._diagnostics
            self._diagnostics_clock = clock_ns
            self._diagnostics_unsubscribe = self.event_bus.subscribe(self._diagnostics_runtime_event)
            service = DiagnosticsService(self.collect_diagnostics,
                preflight_collector or self.collect_diagnostics_preflight, self.event_bus,
                clock_ns=clock_ns, tick_sec=tick_sec)
            self._diagnostics = service
        service.start()
        return service

    def _diagnostics_runtime_event(self, event):
        # Runtime emits while holding its own locks. Never take resources_lock,
        # visit ports, probe the OS or publish another event from this callback.
        if event.type not in ("runtime_state", "fault"):
            return
        running = event.type == "runtime_state" and event.data.get("state") == "running"
        with self._diagnostics_activity_lock:
            if running != self._diagnostics_event_running:
                self._diagnostics_event_running = running
                self._diagnostics_activity_epoch += 1

    def _invalidate_diagnostics(self):
        service = self._diagnostics
        if service is not None:
            service.invalidate(self.snapshot())

    def collect_diagnostics(self):
        before = self.snapshot()
        running = bool(self.runtime_running())
        with self._diagnostics_activity_lock:
            if self._diagnostics_event_running != running:
                self._diagnostics_event_running = running
                self._diagnostics_activity_epoch += 1
            activity_epoch = self._diagnostics_activity_epoch
        now_ns = self._diagnostics_clock()
        active = running and before['active_mode'] == 'ros2' and before['phase'] == 'idle' and not self._diagnostics_closing
        with self.resources_lock:
            ports = [port for owner in self._owners.values() for port in owner.ports()]
        rows = []
        # All port methods take their own small lock; no ROS/system probes here.
        for port in ports[:1025]:
            with port.lock:
                if self._diagnostics_port_epochs.get(port) != activity_epoch:
                    port.set_diagnostics_activity(False, now_ns)
                    self._diagnostics_port_epochs[port] = activity_epoch
                port.set_diagnostics_activity(active and port.binding['enabled'] and not port.closed, now_ns)
                row = port.diagnostics_sample(now_ns)
            row['session_id'] = before['session_id']
            rows.append(row)
        after = self.snapshot()
        consistent = before == after and running == bool(self.runtime_running())
        return {'environment': after, 'runtime_running': running, 'ports': rows,
                'complete': consistent, 'partial_reason': None if consistent else 'environment changed during collection'}

    def collect_diagnostics_preflight(self):
        from .ros2.preflight import collect_preflight
        # Inspect only an already-active adapter. Never import/init ROS to query RMW.
        with self.resources_lock:
            adapter = self._adapter
            rmw = None
            rclpy = getattr(adapter, '_rclpy', None)
            if self._snapshot.active_mode == 'ros2' and getattr(adapter, '_context', None) is not None and rclpy is not None:
                query = getattr(rclpy, 'get_rmw_implementation_identifier', None)
                if query is not None:
                    try: rmw = query()
                    except Exception: pass
        return collect_preflight(runtime_rmw=rmw)

    def diagnostics_snapshot(self):
        if self._diagnostics_closing or self._closed:
            raise EnvironmentBusyError('diagnostics service is closing')
        if self._diagnostics is None:
            raise EnvironmentBusyError('diagnostics service is unavailable')
        return self._diagnostics.snapshot()

    def refresh_diagnostics(self, *, expected_session, expected_revision):
        with self._lock:
            if self._diagnostics_closing or self._closed or self._diagnostics is None:
                raise EnvironmentBusyError('diagnostics service is closing')
            self._check_revision(expected_session=expected_session, expected_revision=expected_revision)
            result = self._diagnostics.request_refresh()
            if result.get('error_code') == 'E_CLOSED':
                raise EnvironmentBusyError('diagnostics service is closing')
            return {'ok': True, 'accepted': True, 'refresh_id': result['refresh_id'], 'environment': self.snapshot()}

    def close_diagnostics(self, timeout=2.0):
        self._diagnostics_closing = True
        if self._diagnostics_unsubscribe is not None:
            self._diagnostics_unsubscribe()
            self._diagnostics_unsubscribe = None
        if self._diagnostics is not None:
            self._diagnostics.close(timeout=timeout)

    def stop_token_valid(self, token, owner_id):
        return bool(token and token == self._stop_token and owner_id in self._stop_owners
                    and time.monotonic() < self._stop_deadline)

    def stop_permission(self, facade):
        token = getattr(facade._hook_local, 'token', None)
        return token if self.stop_token_valid(token, facade.owner_id) else None

    def stop_failed(self, reason):
        self._stop_errors.append(reason)

    def _quiesce(self, reason, operation_id):
        with self.resources_lock:
            owners = list(self._owners.values())
        ports = [port for owner in owners for port in owner.ports()]
        controls = [owner for owner in owners if any(port.native is not None and
                    port.declaration['requires_runtime_running'] for port in owner.ports())]
        self._stop_deadline = time.monotonic() + self.quiesce_timeout
        self._stop_token = operation_id
        self._stop_owners = {owner.owner_id for owner in controls}
        self._stop_errors = []
        if self.action_service is not None:
            self.action_service.request_stops(reason)
        for owner in controls:
            if owner.actor is not None:
                owner.actor.set_stop_token(operation_id)
        try:
            for port in ports:
                port.discard_queue()
            while any(port.status()['in_flight'] for port in ports):
                if time.monotonic() >= self._stop_deadline:
                    raise EnvironmentBusyError('quiesce deadline: publication still in progress')
                time.sleep(0.005)
            for owner in controls:
                actor = owner.actor
                if actor is None or not actor.has_method('on_environment_deactivating'):
                    if self.runtime_running():
                        raise EnvironmentBusyError('ROS controller has no deactivation hook; stop the runtime first')
                    continue
                remaining = self._stop_deadline - time.monotonic()
                if remaining <= 0:
                    raise EnvironmentBusyError('quiesce deadline exceeded')
                try:
                    result = actor.call('on_environment_deactivating', 'ros2', reason, timeout=remaining,
                                        _astrbotex_environment_token=operation_id)
                except FutureTimeoutError as exc:
                    raise EnvironmentBusyError(f'{owner.plugin_id}: deactivation hook exceeded deadline') from exc
                if result is False:
                    raise EnvironmentBusyError('plugin refused environment deactivation')
            if self.action_service is not None and not self.action_service.await_stop_proof(reason):
                raise EnvironmentBusyError(self.action_service.status()['error'] or 'action stop not proven')
            while any((row['queue_depth'] or row['in_flight'] or
                       row.get('pending_commands', 0) or row.get('unresolved_commands', 0))
                      for port in ports if port.declaration['direction'] in ('publish', 'action', 'service')
                      for row in [port.status()]):
                if time.monotonic() >= self._stop_deadline:
                    raise EnvironmentBusyError('quiesce deadline: stop publication or command outcome unresolved')
                time.sleep(0.005)
            if self._stop_errors:
                raise EnvironmentBusyError('; '.join(self._stop_errors))
        finally:
            self._stop_token = None
            self._stop_owners = set()
            for owner in controls:
                if owner.actor is not None:
                    owner.actor.set_stop_token(None)
            for port in ports:
                port.discard_queue()

    def _check_revision(self, expected_revision=None, expected_session=None):
        if expected_session is not None and expected_session != self._snapshot.session_id:
            raise EnvironmentRevisionConflict("environment session changed; refresh first")
        if expected_revision is not None and (isinstance(expected_revision, bool) or not isinstance(expected_revision, int) or expected_revision != self._snapshot.revision):
            raise EnvironmentRevisionConflict("environment revision changed; refresh first")

    def select(self, mode, *, expected_revision=None, expected_session=None):
        if mode not in ENVIRONMENT_MODES: raise ValueError(f"unsupported environment: {mode}")
        with self._lock:
            if self._closed: raise EnvironmentBusyError("environment manager is closed")
            self._check_revision(expected_revision, expected_session)
            if self._snapshot.phase in ("starting", "stopping"):
                if mode == self._snapshot.desired_mode:
                    return {"ok": True, "accepted": True, "changed": False, "operation_id": self._snapshot.operation_id, "environment": self.snapshot()}
                raise EnvironmentBusyError("another environment operation is running")
            if mode == self._snapshot.active_mode and self._snapshot.phase == "idle":
                return {"ok": True, "accepted": False, "changed": False, "environment": self.snapshot()}
            if self.decision_service is not None:
                self.decision_service.request_stop('environment_switch')
            if self.action_service is not None:
                self.action_service.revoke()
            if mode == 'ros2' and self._snapshot.active_mode == 'ros2':
                raise EnvironmentBusyError('finish deactivating the retained ROS environment before enabling it again')
            # Never tear down a live controller's output path without its stop protocol.
            if self._snapshot.active_mode == "ros2" and self.runtime_running():
                if any(p.declaration["requires_runtime_running"] and p.native is not None and
                       (f.actor is None or not f.actor.has_method('on_environment_deactivating'))
                       for f in list(self._owners.values()) for p in f.ports()):
                    raise EnvironmentBusyError("ROS 控制输出正在运行；请先停止相关运行任务再切换环境")
            op = uuid.uuid4().hex
            previous = self._snapshot.active_mode
            self._snapshot.desired_mode = mode
            self._snapshot.phase = "stopping" if previous == "ros2" else "starting"
            self._snapshot.last_error = None
            self._snapshot.operation_id = op
            self._snapshot.revision += 1
            self.accepting = False
            self._operations[op] = {"operation_id": op, "mode": mode, "from": previous, "phase": self._snapshot.phase, "started_at": time.time()}
            while len(self._operations) > 32: self._operations.pop(next(iter(self._operations)))
            self._worker = threading.Thread(target=self._transition, args=(mode, op), name="ex-environment-switch", daemon=True)
            self._worker.start()
        self._invalidate_diagnostics()
        if self.decision_service is not None:
            self.decision_service.request_stop('environment_switch')
        self._emit_change("environment switching")
        return {"ok": True, "accepted": True, "changed": True, "operation_id": op, "environment": self.snapshot()}

    def _transition(self, mode, op):
        candidate = None
        persisted = False
        old = self._adapter
        original_config = copy.deepcopy(self._config)
        try:
            if mode == 'normal' and self._snapshot.active_mode == 'ros2':
                self._quiesce('switch to normal', op)
            elif self.action_service is not None and not self.action_service.stop_actions('environment switch'):
                raise EnvironmentBusyError(self.action_service.status()['error'] or 'action stop not proven')
            with self.resources_lock:
                with self._lock:
                    old = self._adapter
                    config = copy.deepcopy(self._config)
                    generation = self._snapshot.generation + 1
                if mode == "ros2":
                    candidate = self._adapter_factory("ros2", self._effective_config(config['ros2'])[0])
                    if hasattr(candidate, 'set_change_callback'):
                        candidate.set_change_callback(self._adapter_changed)
                    if hasattr(candidate, 'set_recovery_context'):
                        candidate.set_recovery_context(self._snapshot.session_id, generation)
                    if hasattr(candidate, 'set_recovery_tick'):
                        candidate.set_recovery_tick(lambda lane:self.target_registry.tick(lane=lane))
                    candidate.start()
                    for facade in list(self._owners.values()):
                        for port in facade.ports(): candidate.attach(port, generation)
                else:
                    config['selected_mode'] = mode
                    self._save_config(config)
                    persisted = True
                    old.close("switch to normal")
                    for facade in list(self._owners.values()):
                        for port in facade.ports(): port.unavailable()
                    candidate = NormalEnvironmentAdapter()
                    candidate.start()
                config["selected_mode"] = mode
                if not persisted:
                    self._save_config(config)
                    persisted = True
                with self._lock:
                    self._adapter = candidate
                    self._config = config
                    self._snapshot.active_mode = mode
                    self._snapshot.phase = "idle"
                    self._snapshot.generation = generation
                    self._snapshot.health = "ok"
                    self._snapshot.revision += 1
                    self.accepting = mode == "ros2"
                    self._operations[op].update(phase="completed", finished_at=time.time(), result="ok")
        except Exception as exc:
            if candidate is not None and candidate is not self._adapter:
                try: candidate.close("failed transition")
                except Exception: pass
            if persisted:
                try:
                    self._save_config(original_config)
                except Exception as rollback_error:
                    exc = RuntimeError(f'{exc}; config rollback failed: {rollback_error}')
            with self._lock:
                self._snapshot.phase = "failed"
                self._snapshot.health = "degraded"
                code = 'quiesce_failed' if isinstance(exc, (EnvironmentBusyError, TimeoutError)) else 'environment_transition_failed'
                self._snapshot.last_error = {"code": code, "message": str(exc), "mode": mode}
                self._snapshot.revision += 1
                self._operations[op].update(phase="failed", finished_at=time.time(), error=copy.deepcopy(self._snapshot.last_error))
        finally:
            self._invalidate_diagnostics()
            self._emit_change("environment operation finished")

    def get_operation(self, operation_id):
        with self._lock: return copy.deepcopy(self._operations.get(operation_id))

    def register_owner(self, facade):
        with self.resources_lock:
            if self._closed: raise EnvironmentBusyError("environment manager is closed")
            self._owners[facade.owner_id] = facade

    def unregister_owner(self, facade):
        with self.resources_lock: self._owners.pop(facade.owner_id, None)
        self._emit_change("ROS plugin owner removed", plugin_id=facade.plugin_id)

    def subscription_mirror(self, message_type: str, topic: str) -> _SubscriptionMirror:
        """Return a lazy, closeable reader that never consumes a plugin's queue."""
        return _SubscriptionMirror(self, message_type, topic)

    def _mirror_source(self, message_type, topic):
        # Called with resources_lock held. Fallback subscriptions have private queues.
        for owner in self._owners.values():
            if owner.closed or owner.plugin_id == "worldstate_inputs":
                continue
            for port in owner.ports():
                if (not port.closed and port.declaration["direction"] == "subscribe"
                        and port.binding["enabled"] and port.binding["message_type"] == message_type
                        and (port.resolved_topic or port.binding["topic"]) == topic):
                    return port
        return None

    def attach_port(self, port):
        with self.resources_lock:
            if self._snapshot.active_mode == "ros2" and self._snapshot.phase == "idle":
                self._adapter.attach(port, self._snapshot.generation)
            else: port.unavailable()
        self._emit_change("ROS endpoint changed", plugin_id=port.facade.plugin_id)

    def detach_port(self, port):
        with self.resources_lock:
            detach = getattr(self._adapter, "detach", None)
            if detach: detach(port)
            else: port.unavailable()
        self._emit_change("ROS endpoint removed", plugin_id=port.facade.plugin_id)

    def graph(self):
        with self._lock: adapter = self._adapter; snapshot = self.snapshot()
        return {**adapter.graph(), "environment": snapshot, "generation": snapshot["generation"]}

    def endpoints(self):
        with self.resources_lock:
            rows = [p.status() for f in self._owners.values() for p in f.ports()]
        snapshot = self.snapshot()
        return {"received": [r for r in rows if r["direction"] == "subscribe"],
                "sent": [r for r in rows if r["direction"] == "publish"],
                "commands": [r for r in rows if r["direction"] in ('action', 'service')],
                "refreshed_at": time.time(), "environment": snapshot, "generation": snapshot["generation"]}

    def configure_ros2(self, raw, *, expected_revision=None, expected_session=None):
        with self._lock:
            self._check_revision(expected_revision, expected_session)
            if self._snapshot.phase in ("starting", "stopping"): raise EnvironmentBusyError("switch in progress")
            config = copy.deepcopy(self._config)
            _, locked = self._effective_config(config['ros2'])
            if isinstance(raw, dict):
                for key, item in locked.items():
                    if key in raw and raw[key] != item['value']:
                        raise ValueError(f'{key} is locked by {item["source"]}')
            config["ros2"] = environment_config(raw, config["ros2"])
            self._save_config(config)
            self._config = config
            self._snapshot.revision += 1
            active = self._snapshot.active_mode == "ros2"
        self._invalidate_diagnostics()
        self._emit_change("environment config saved")
        return {"ok": True, "saved": True, "applied": not active, "restart_required": active,
                "config": copy.deepcopy(config["ros2"]), "environment": self.snapshot()}

    def refresh(self):
        adapter = self._adapter
        if hasattr(adapter, "refresh"): adapter.refresh()
        return {"ok": True, "accepted": True, "environment": self.snapshot()}

    def interfaces(self):
        if self._snapshot.active_mode == "ros2":
            result = self._adapter.interfaces()
            result['environment'] = self.snapshot()
            return result
        return {"packages": [], "checks": [], "state": "waiting_environment", "restart_required_for_new_packages": True}

    def check_interface(self, message_type):
        from .contracts import INTERFACE_TYPE
        if not isinstance(message_type, str) or not INTERFACE_TYPE.fullmatch(message_type): raise ValueError("invalid message_type")
        if self._snapshot.active_mode != "ros2":
            return {"message_type": message_type, "available": False, "code": "waiting_environment", "message": "请先启用 ROS 2 环境"}
        return self._adapter.check_interface(message_type)

    def reload(self):
        with self._lock: self._config = self._load_config()

    def restore_selected_mode(self):
        selected = self._config['selected_mode']
        if selected != 'normal':
            return self.select(selected)
        return None

    def reset_after_restore(self):
        self._invalidate_diagnostics()
        if self.action_service is not None:
            self.action_service.revoke()
            if not self.action_service.stop_actions('snapshot restore'):
                raise EnvironmentBusyError(self.action_service.status()['error'] or 'action stop not proven')
        self._finish_worker()
        with self.resources_lock:
            self.accepting = False
            self._adapter.close("snapshot restore")
            for owner in list(self._owners.values()): owner.close()
            self._adapter = NormalEnvironmentAdapter()
            self._adapter.start()
            with self._lock:
                self._snapshot.active_mode = self._snapshot.desired_mode = "normal"
                self._snapshot.phase = "idle"
                self._snapshot.health = "ok"
                self._snapshot.last_error = self._snapshot.operation_id = None
                self._snapshot.generation += 1
                self._snapshot.revision += 1
        self._invalidate_diagnostics()
        self._emit_change("environment reset after restore")

    def _finish_worker(self):
        worker = self._worker
        if worker and worker is not threading.current_thread():
            worker.join(timeout=5.0)
            if worker.is_alive(): raise EnvironmentBusyError("environment operation has not stopped")

    def close(self, reason="shutdown", *, close_diagnostics=True):
        # Diagnostic failures must never bypass the existing stop proof.
        diagnostics_error = None
        if close_diagnostics:
            try:
                self.close_diagnostics()
            except Exception as exc:
                diagnostics_error = exc
        if self.action_service is not None:
            self.action_service.revoke()
        self._finish_worker()
        self.accepting = False
        errors = []
        if self._snapshot.active_mode == 'ros2':
            try:
                self._quiesce(reason, uuid.uuid4().hex)
            except Exception as exc:
                errors.append(str(exc))
        elif self.action_service is not None and not self.action_service.stop_actions(reason):
            errors.append(self.action_service.status()['error'] or 'action stop not proven')
        if errors:
            raise EnvironmentBusyError('; '.join(errors))
        with self.resources_lock:
            self._closed = True
            try:
                self._adapter.close(reason)
            except Exception as exc:
                errors.append(str(exc))
            for owner in list(self._owners.values()):
                try:
                    owner.close()
                except Exception as exc:
                    errors.append(str(exc))
        if errors:
            raise EnvironmentBusyError('; '.join(errors))

        if self.recovery is not None: self.recovery.close()
        for transport in self._handle_recovery_transports.values(): transport.close()
        self._handle_recovery_transports.clear()
        self.target_registry.close()
        if diagnostics_error is not None:
            raise diagnostics_error

    def _adapter_changed(self, kind):
        self._emit_change('ROS resources changed', event_type=kind)

    def _emit_change(self, message, event_type='environment_changed', **data):
        snapshot = self.snapshot()
        if self.action_service is not None:
            self.action_service.update_versions(environment_revision=snapshot['revision'])
        self.event_bus.emit(event_type, message, session_id=snapshot["session_id"], revision=snapshot["revision"],
                            generation=snapshot["generation"], **data)
