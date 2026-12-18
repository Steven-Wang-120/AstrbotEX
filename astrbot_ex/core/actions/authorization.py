"""B03 step 2: real parent-authorization issuance and the pre-send guard.

One object owns both halves of the same trust chain:

* ``issue`` runs on a plugin thread and turns a *live, admitted* parent command into a
  ``ParentAuthorization``. Every signed fact comes from framework state - the
  dispatcher's registered owner slot and live table, the durable ActionLedger snapshot,
  and the port object owned by the trusted ``PluginRosFacade``. A plugin can only name
  a parent command id and a port id; it cannot supply a facade, an action id, a
  resource list, a generation or a session.
* ``verify`` / ``execute_send`` run on the native callback thread. They read only
  in-memory state: the issuance record (the original object plus an independent copy of
  every signed field), the dispatcher's live table, its gate/epoch/context, the parent
  lease and the segment deadline frozen into the intent record. No ledger read, no
  database, no port lock - so the guard can run inside ``dispatcher._lock`` and the
  native send happens in the very same critical section as the re-check.

Honest boundary: in-process Python is not a plugin sandbox. What this module enforces
is that the *normal API*, field tampering, a fresh mint from the private factory, a
``dataclasses.replace`` copy or an old id cannot grant a send: an authorization is only
usable while the exact object that was issued is still registered against the exact
live command, context and gate epoch that produced it.

Lock order: ``issue`` reads the facade handle and the port facts with those locks taken
separately and released immediately, and never while holding ``dispatcher._lock``.
``execute_send`` is entered by the port's send path, which already holds
``port.lock``, so the only new edge stays ``port.lock -> dispatcher._lock``.
"""
from __future__ import annotations

import json
import threading
import time
from typing import Any, Callable

from .ledger import OwnerBinding
from .models import ActionStatus, MAX_LEASE_MS
from ..environments.command_contract import (
    CommandContractError,
    ControlledSendFacts,
    ParentAuthorization,
    SendPermitRejected,
    VerificationDecision,
    _issue_for_framework,
)

_LIVE_PARENT_STATUSES = frozenset(
    (ActionStatus.ADMITTED, ActionStatus.ACCEPTED, ActionStatus.RUNNING))

#: Bounded issuance registry. Entries are dropped when their live command disappears or
#: when the bound is reached, so a long-lived process cannot grow this without limit.
_MAX_ISSUED = 4096


def _scope_of(authorization: ParentAuthorization) -> tuple[Any, ...]:
    """Independent copy of every signed field, in one comparable tuple."""
    return (
        authorization.authorization_id,
        authorization.parent_command_id,
        authorization.owner_id,
        authorization.generation,
        authorization.task_id,
        authorization.facade_owner_id,
        authorization.port_id,
        authorization.endpoint_topic,
        authorization.interface_type,
        authorization.environment_generation,
        authorization.binding_generation,
        authorization.resources,
        authorization.expires_monotonic_ns,
        authorization.session_id,
    )


class _Issued:
    """One issuance record: object identity, field scope copy, and fixed dispatcher scope."""

    __slots__ = ("authorization", "scope", "live", "context", "gate_epoch", "issued_ns",
                 "owner_id", "generation", "parent_command_id")

    def __init__(self, authorization: ParentAuthorization, live: Any, context: Any,
                 gate_epoch: int, issued_ns: int) -> None:
        self.authorization = authorization
        self.scope = _scope_of(authorization)
        self.live = live
        self.context = context
        self.gate_epoch = gate_epoch
        self.issued_ns = issued_ns
        self.owner_id = authorization.owner_id
        self.generation = authorization.generation
        self.parent_command_id = authorization.parent_command_id


def _reject(code: str, reason: str) -> None:
    raise SendPermitRejected(code, reason)


class ParentAuthorizationService:
    """Issuer, verifier and send guard over one ``ActionDispatcher``.

    ``session_provider`` is read on every call: the contract session is the environment
    session, which is only valid once the environment manager exists. A missing session
    refuses issuance; it is never cached into a stale value.
    """

    def __init__(self, dispatcher: Any, *, session_provider: Callable[[], str | None],
                 ttl_ms: int = 5000, ledger_timeout: float = 2.0,
                 clock_ns: Callable[[], int] = time.monotonic_ns) -> None:
        if dispatcher is None:
            raise ValueError("a dispatcher is required")
        if not callable(session_provider):
            raise TypeError("session_provider must be callable")
        if type(ttl_ms) is not int or not 0 < ttl_ms <= MAX_LEASE_MS:
            raise ValueError("ttl_ms must be a positive integer number of milliseconds")
        if (isinstance(ledger_timeout, bool) or not isinstance(ledger_timeout, (int, float))
                or not ledger_timeout > 0):
            raise ValueError("ledger_timeout must be a positive number of seconds")
        if not callable(clock_ns):
            raise TypeError("clock_ns must be callable")
        self._dispatcher = dispatcher
        self._session_provider = session_provider
        self._ttl_ms = ttl_ms
        self._ledger_timeout = float(ledger_timeout)
        self._clock_ns = clock_ns
        self._lock = threading.RLock()
        self._issued: dict[int, _Issued] = {}
        self._facades: dict[str, tuple[OwnerBinding, Any]] = {}

    # -- session ----------------------------------------------------------
    def session_id(self) -> str | None:
        """Current contract session, read from the provider every time."""
        try:
            value = self._session_provider()
        except Exception:
            return None
        if not isinstance(value, str) or not value:
            return None
        return value

    # -- composition wiring ----------------------------------------------
    def register_owner(self, binding: OwnerBinding, facade: Any) -> None:
        """Trusted composition hook: this facade is the one that issues for this owner."""
        if not isinstance(binding, OwnerBinding):
            raise ValueError("binding must be an OwnerBinding")
        if facade is None:
            raise ValueError("facade is required")
        owners = getattr(self._dispatcher, "_owners", None)
        lock = getattr(self._dispatcher, "_lock", None)
        if owners is not None and lock is not None:
            with lock:
                owner = owners.get(binding.owner)
            if owner is None or owner.binding != binding:
                raise ValueError("owner is not registered with the dispatcher")
        with self._lock:
            self._facades[binding.owner] = (binding, facade)

    def unregister_owner(self, binding: OwnerBinding) -> None:
        """Trusted unload hook: forget the facade and every authorization it issued."""
        if not isinstance(binding, OwnerBinding):
            raise ValueError("binding must be an OwnerBinding")
        with self._lock:
            entry = self._facades.get(binding.owner)
            if entry is not None and entry[0] == binding:
                del self._facades[binding.owner]
            stale = [key for key, record in self._issued.items()
                     if record.owner_id == binding.owner
                     and record.generation == binding.generation]
            for key in stale:
                del self._issued[key]

    # -- issuance ---------------------------------------------------------
    def issue(self, binding: OwnerBinding, *, facade: Any, parent_command_id: str,
              port_id: str) -> ParentAuthorization:
        """Mint one authorization for a live parent command on a controlled port.

        Order: owner slot, trusted facade and real port facts, the live command's own
        action id and manifest resources, the durable ledger snapshot (outside every
        lock, bounded), then one short dispatcher lock section that re-checks the live
        command against the current context/gate/epoch and freezes the expiry.
        """
        dispatcher = self._dispatcher
        if not isinstance(binding, OwnerBinding):
            raise CommandContractError("authorization_scope_mismatch", "binding",
                                       "an OwnerBinding is required")
        if not isinstance(parent_command_id, str) or not parent_command_id:
            raise CommandContractError("authorization_parent_not_live", "parent_command_id",
                                       "a nonempty parent command id is required")
        if not isinstance(port_id, str) or not port_id:
            raise CommandContractError("controlled_port_unauthorized", "port_id",
                                       "a nonempty port id is required")

        with dispatcher._lock:
            owner = dispatcher._owners.get(binding.owner)
            if owner is None or owner.binding != binding:
                raise CommandContractError(
                    "authorization_scope_mismatch", "binding",
                    "the binding is not the live owner generation")
            if dispatcher._closed or dispatcher._blocked:
                raise CommandContractError("authorization_parent_not_live", "dispatcher",
                                           "the action gate is closed")

        with self._lock:
            entry = self._facades.get(binding.owner)
        if entry is None or entry[0] != binding or entry[1] is not facade:
            raise CommandContractError(
                "authorization_scope_mismatch", "facade",
                "the facade is not the trusted instance registered for this owner")

        facts = self._port_facts(facade, port_id)
        # The live port policy must still be the one the registered manifest declares:
        # mutating the in-process declaration is not a grant.
        registered = next((item for item in owner.manifest.ros2_ports
                           if isinstance(item, dict) and item.get("id") == port_id), None)
        if registered is None:
            raise CommandContractError(
                "controlled_port_unauthorized", "port_id",
                "the port is not declared by the registered manifest")
        declared_policy = registered.get("controlled") or {"enabled": False, "actions": {}}
        if self._policy_scope(declared_policy) != facts["policy"]:
            raise CommandContractError(
                "controlled_port_unauthorized", "port_id",
                "the live port policy differs from the registered manifest declaration")

        with dispatcher._lock:
            live = dispatcher._live.get(parent_command_id)
            if live is None or live.owner is not owner:
                raise CommandContractError(
                    "authorization_parent_not_live", "parent_command_id",
                    "no live parent command belongs to this owner")
            action_id = live.command.action_id
            context = live.context
            if context is None:
                raise CommandContractError("authorization_parent_not_live", "parent_command_id",
                                           "the parent has no trusted context")
            remaining = (min(live.deadline_ns, context.expires_ns) - self._clock_ns()) / 1e9
            # Observation can wait only inside the existing lease. Neither read
            # gets a fresh budget, and completing a read never renews authority.
            read_deadline = time.monotonic() + min(self._ledger_timeout, max(0.0, remaining))

        declared = facts["actions"].get(action_id)
        if declared is None or not declared:
            raise CommandContractError(
                "controlled_action_undeclared", "action_id",
                f"action {action_id!r} is not declared as controlled on port {port_id!r}")
        declaration = owner.manifest.by_id(action_id)
        if declaration is None or not declaration.resources:
            raise CommandContractError(
                "controlled_action_undeclared", "action_id",
                f"action {action_id!r} declares no resources this parent can hold")
        if not set(declared).issubset(set(declaration.resources)):
            raise CommandContractError(
                "controlled_action_undeclared", "resources",
                "the controlled port declares resources outside the action manifest")
        port_resources = tuple(declared)

        snapshot, durable_task = self._ledger_authority(parent_command_id, read_deadline)
        if snapshot is None or snapshot.status not in _LIVE_PARENT_STATUSES:
            raise CommandContractError("authorization_parent_not_live", "parent_command_id",
                                       "the parent command is not admitted, accepted or running")
        if snapshot.owner != binding.owner or snapshot.generation != binding.generation:
            raise CommandContractError("authorization_scope_mismatch", "binding",
                                       "the ledger row belongs to another owner or generation")
        held = snapshot.held_resources
        if not held or not set(port_resources).issubset(set(held)):
            raise CommandContractError(
                "authorization_resource_mismatch", "resources",
                "the parent command does not hold every resource this controlled action needs")
        canonical_session, canonical_resources = self._canonical_binding(snapshot)
        if canonical_resources != tuple(sorted(held)):
            raise CommandContractError(
                "authorization_resource_mismatch", "resources",
                "the canonical command and the held resources disagree")

        with dispatcher._lock:
            current = dispatcher._live.get(parent_command_id)
            context = current.context if current is not None else None
            if current is None or current is not live or current.owner is not owner:
                raise CommandContractError("authorization_parent_not_live", "parent_command_id",
                                           "the live parent command changed during issuance")
            if current.status not in _LIVE_PARENT_STATUSES:
                raise CommandContractError("authorization_parent_not_live", "parent_command_id",
                                           "the parent command reached a terminal status")
            if current.stop_requested or current.send_revoked:
                raise CommandContractError("authorization_parent_not_live", "parent_command_id",
                                           "the parent command stop or send revocation is set")
            if context is not dispatcher._context:
                raise CommandContractError("authorization_parent_not_live", "parent_command_id",
                                           "the trusted context was replaced")
            if context.gate_epoch != dispatcher._epoch:
                raise CommandContractError("authorization_parent_not_live", "parent_command_id",
                                           "the action gate epoch changed")
            if dispatcher._versions != (context.catalog_revision, context.config_revision,
                                        context.environment_revision):
                raise CommandContractError("authorization_parent_not_live", "parent_command_id",
                                           "framework versions changed")
            if dispatcher._runtime_state != context.runtime_state:
                raise CommandContractError("authorization_parent_not_live", "parent_command_id",
                                           "the runtime state changed")
            if context.ex_session != canonical_session:
                raise CommandContractError(
                    "authorization_scope_mismatch", "ex_session",
                    "the live business session differs from the durable command record")
            if not context.task_id or context.task_id != durable_task:
                raise CommandContractError("authorization_scope_mismatch", "task_id",
                                           "trusted context and durable parent task differ")
            trusted_task = context.task_id
            now = self._clock_ns()
            expires = min(context.expires_ns, current.deadline_ns,
                          now + self._ttl_ms * 1_000_000)
            if expires <= now or now >= current.deadline_ns or now >= context.expires_ns:
                raise CommandContractError("authorization_parent_not_live", "expires",
                                           "the parent lease or trusted context has expired")
            gate_epoch = dispatcher._epoch

        session = self.session_id()
        if session is None:
            raise CommandContractError("session_mismatch", "session_id",
                                       "the command contract session is not available")

        authorization = _issue_for_framework(
            parent_command_id=parent_command_id,
            owner_id=binding.owner,
            generation=binding.generation,
            task_id=trusted_task,
            facade_owner_id=facts["facade_owner_id"],
            port_id=port_id,
            endpoint_topic=facts["endpoint_topic"],
            interface_type=facts["interface_type"],
            environment_generation=facts["environment_generation"],
            binding_generation=facts["binding_generation"],
            resources=port_resources,
            expires_monotonic_ns=expires,
            session_id=session,
        )
        self._remember(_Issued(authorization, live, context, gate_epoch, now))
        return authorization

    # -- verification -----------------------------------------------------
    def verify(self, authorization: Any, *, port_id: str, facade_owner_id: str,
               generation: int, endpoint_topic: str, interface_type: str,
               binding_generation: int, now_monotonic_ns: int) -> VerificationDecision:
        """Verifier seam: pure in-memory re-check; never raises, never reads the ledger."""
        try:
            # The session is read before the dispatcher lock on purpose: reading it
            # inside would add the reverse edge ``dispatcher._lock -> manager._lock``
            # because the environment manager takes its own lock in ``snapshot()`` and
            # already calls ``dispatcher.update_versions`` under it.
            session = self.session_id()
            with self._dispatcher._lock:
                self._check_locked(
                    authorization, session=session, port_id=port_id,
                    facade_owner_id=facade_owner_id, generation=generation,
                    endpoint_topic=endpoint_topic, interface_type=interface_type,
                    binding_generation=binding_generation)
        except SendPermitRejected as exc:
            return VerificationDecision(False, f"{exc.code}: {exc.reason}")
        except Exception as exc:  # never let a verifier fault look like success
            return VerificationDecision(False, f"{type(exc).__name__}: {exc}")
        return VerificationDecision(True)

    # -- send guard -------------------------------------------------------
    def execute_send(self, facts: Any, send: Callable[[], Any]) -> Any:
        """Re-check and perform the native send in one ``dispatcher._lock`` section.

        Refusals raise ``SendPermitRejected`` before ``send`` is called. An exception
        raised by ``send`` itself propagates unchanged: the caller must treat the
        outcome as unknown, never as "provably not sent".
        """
        if not isinstance(facts, ControlledSendFacts):
            raise SendPermitRejected("invalid_contract_request",
                                     "ControlledSendFacts is required")
        authorization = facts.authorization
        # Session read before the lock: see the lock-order note in ``verify``.
        session = self.session_id()
        with self._dispatcher._lock:
            now = self._clock_ns()
            # The shared check covers the registered record, the current parent status
            # (stop/terminal/send_revoked), the authorization and lease expiries, the
            # observation freshness and the dispatcher's own send permit. Only the
            # segment-specific deadline is left for this method.
            self._check_locked(
                authorization, session=session, port_id=facts.port_id,
                facade_owner_id=facts.facade_owner_id,
                generation=facts.environment_generation,
                endpoint_topic=facts.endpoint_topic,
                interface_type=facts.interface_type,
                binding_generation=facts.binding_generation)
            if facts.deadline_session_id != authorization.session_id:
                _reject("session_mismatch",
                        "the segment deadline belongs to another session")
            if facts.deadline_monotonic_ns <= now:
                _reject("segment_deadline_expired",
                        "the segment deadline expired before this send")
            return send()

    # -- internals --------------------------------------------------------
    def _check_locked(self, authorization: Any, *, session: str | None, port_id: str,
                      facade_owner_id: str, generation: int, endpoint_topic: str,
                      interface_type: str, binding_generation: int) -> None:
        """All in-memory checks; caller holds ``dispatcher._lock`` and passed the session."""
        if not isinstance(authorization, ParentAuthorization):
            _reject("authorization_unregistered",
                    "the authorization is not a framework-minted object")
        # Identity lookup: the registry is keyed by the issued object itself, so a copy
        # with identical fields (``dataclasses.replace``, a fresh mint at the same
        # content address) never resolves to an existing registration.
        record = self._issued.get(id(authorization))
        if record is None or record.authorization is not authorization:
            _reject("authorization_unregistered",
                    "this object was not issued by this service")
        if _scope_of(authorization) != record.scope:
            # A frozen dataclass is not an argument: prove the check uses the copy.
            self._issued.pop(id(authorization), None)
            _reject("authorization_unregistered",
                    "authorization fields changed after issuance")
        dispatcher = self._dispatcher
        if dispatcher._live.get(record.parent_command_id) is not record.live:
            _reject("authorization_unregistered", "the parent command is no longer live")
        if record.context is not dispatcher._context:
            _reject("authorization_unregistered", "the trusted context was replaced")
        if record.gate_epoch != dispatcher._epoch:
            _reject("authorization_unregistered", "the action gate epoch changed")
        # The registered live object is still the same; now re-read *current* parent
        # facts. ``verify`` and ``execute_send`` share this so an enqueue can never be
        # validated against a parent that has already stopped, finished or expired.
        live = record.live
        if live.status not in _LIVE_PARENT_STATUSES:
            _reject("send_permit_revoked", "the parent command reached a terminal status")
        if live.stop_requested:
            _reject("send_permit_revoked", "the parent command stop was requested")
        if live.send_revoked:
            _reject("send_permit_revoked", "the parent command send permit was revoked")

        if authorization.port_id != port_id:
            _reject("authorization_scope_mismatch", "the authorization names another port")
        if authorization.facade_owner_id != facade_owner_id:
            _reject("authorization_scope_mismatch",
                    "the authorization was issued for another facade instance")
        if authorization.endpoint_topic != endpoint_topic:
            _reject("authorization_scope_mismatch", "the endpoint differs from the binding")
        if authorization.interface_type != interface_type:
            _reject("authorization_scope_mismatch", "the interface differs from the binding")
        if authorization.environment_generation != generation:
            _reject("authorization_scope_mismatch", "the environment generation differs")
        if authorization.binding_generation != binding_generation:
            _reject("authorization_scope_mismatch", "the port binding generation differs")
        if session is None:
            _reject("session_mismatch", "the command contract session is not available")
        if authorization.session_id != session:
            _reject("session_mismatch", "the authorization session is no longer current")
        if authorization.owner_id != record.owner_id:
            _reject("authorization_unregistered", "the owner changed after issuance")
        if authorization.generation != record.generation:
            _reject("authorization_unregistered", "the plugin generation changed after issuance")
        # Expiry is checked here, not only at send time, so a queued segment is never
        # accepted on behalf of an already expired authorization.
        now = self._clock_ns()
        if authorization.expires_monotonic_ns <= now:
            _reject("authorization_expired", "the authorization expired")
        if live.deadline_ns <= now:
            _reject("send_permit_revoked", "the parent lease expired")
        if record.context.expires_ns <= now:
            _reject("send_permit_revoked", "the trusted context expired")
        # One shared live-permit check covers the remaining dispatcher facts: gate,
        # block, versions, runtime state, owner slot, parent lease/context expiry and
        # the required-observation freshness. It takes the same re-entrant lock.
        if not dispatcher.parent_send_permit(
                record.parent_command_id, OwnerBinding(record.owner_id, record.generation), port_id=port_id):
            _reject("send_permit_revoked",
                    "the dispatcher revoked the parent send permit")

    def _ledger_authority(self, parent_command_id: str, deadline: float) -> Any:
        def remaining():
            value = deadline - time.monotonic()
            if value <= 0:
                raise TimeoutError("parent authority observation deadline")
            return value
        try:
            remaining()
            snapshot = self._dispatcher.ledger.get(parent_command_id).result(remaining())
            remaining()
            task = self._dispatcher.ledger.trusted_task_id(parent_command_id).result(remaining())
            remaining()
            return snapshot, task
        except CommandContractError:
            raise
        except Exception as exc:
            raise CommandContractError(
                "authorization_parent_not_live", "parent_command_id",
                f"the ledger could not be read: {type(exc).__name__}: {exc}") from exc

    @staticmethod
    def _canonical_binding(snapshot: Any) -> tuple[str, tuple[str, ...]]:
        """Read the durable command envelope; the ledger stores it as a JSON string."""
        canonical = snapshot.canonical_command
        try:
            data = json.loads(canonical) if isinstance(canonical, str) else canonical
            command = data["command"]
            session = command["ex_session"]
            resources = data.get("resources") or ()
            if not isinstance(session, str) or not session:
                raise ValueError("missing ex_session")
            if isinstance(resources, (str, bytes)):
                raise ValueError("invalid resources")
            names = tuple(sorted(str(name) for name in resources))
        except (KeyError, TypeError, ValueError) as exc:
            raise CommandContractError(
                "authorization_scope_mismatch", "canonical_command",
                f"the durable command record is malformed: {type(exc).__name__}: {exc}") from exc
        return session, names

    def _port_facts(self, facade: Any, port_id: str) -> dict[str, Any]:
        """Snapshot the real port object; never accept caller-provided facts."""
        try:
            if facade.closed:
                raise CommandContractError("controlled_port_unauthorized", "port_id",
                                           "the facade is closed")
            with facade._lock:
                handle = facade._handles.get(port_id)
        except CommandContractError:
            raise
        except Exception as exc:
            raise CommandContractError(
                "controlled_port_unauthorized", "port_id",
                f"the port handle is unavailable: {type(exc).__name__}: {exc}") from exc
        port = getattr(handle, "_port", None)
        if port is None:
            raise CommandContractError("controlled_port_unauthorized", "port_id",
                                       "the port has no handle on the trusted facade")
        with port.lock:
            declaration = port.declaration
            policy = declaration.get("controlled")
            if declaration.get("direction") != "action" or not isinstance(policy, dict) \
                    or policy.get("enabled") is not True:
                raise CommandContractError(
                    "controlled_port_unauthorized", "port_id",
                    "the port is not declared as a controlled action port")
            actions = policy.get("actions")
            if not isinstance(actions, dict):
                raise CommandContractError(
                    "controlled_port_unauthorized", "port_id",
                    "the controlled policy carries no action allow-list")
            snapshot = {
                "port_id": port_id,
                "facade_owner_id": facade.owner_id,
                "endpoint_topic": port.resolved_topic or port.binding.get("topic"),
                "interface_type": port.binding.get("message_type"),
                "environment_generation": port.generation,
                "binding_generation": port.binding_generation,
                "bound": port.native is not None and not port.closed,
                "policy": self._policy_scope(policy),
                "actions": {name: tuple(resources) for name, resources in actions.items()},
            }
        endpoint = snapshot["endpoint_topic"]
        interface = snapshot["interface_type"]
        if not snapshot["bound"]:
            raise CommandContractError("port_not_bound", "port_id",
                                       "the controlled port has no bound native endpoint")
        if (not isinstance(endpoint, str) or not endpoint.startswith("/")
                or not isinstance(interface, str) or not interface):
            raise CommandContractError("port_not_bound", "port_id",
                                       "the controlled port exposes no resolved endpoint/interface")
        return snapshot

    @staticmethod
    def _policy_scope(policy: dict[str, Any]) -> tuple[bool, tuple[tuple[str, tuple[str, ...]], ...]]:
        """A comparable copy of a registered ``controlled`` policy (order-independent)."""
        actions = policy.get("actions") or {}
        return (policy.get("enabled") is True,
                tuple(sorted((str(name), tuple(resources))
                             for name, resources in actions.items())))

    def _remember(self, record: _Issued) -> None:
        # Keyed by object identity, never by the content address: one live parent
        # command may hold several stable child segments, each with its own issued
        # authorization, and two of them can legitimately share every signed field
        # (same port, same resources, same frozen expiry). Keying by
        # ``authorization_id`` would make the second issuance overwrite the first and
        # silently invalidate an authorization that was already queued. The record
        # keeps a strong reference to its object, so ``id()`` cannot be recycled while
        # the entry is registered.
        with self._lock:
            self._issued[id(record.authorization)] = record
            if len(self._issued) > _MAX_ISSUED:
                self._prune_locked()

    def _prune_locked(self) -> None:
        live_table = self._dispatcher._live
        for key in [key for key, record in self._issued.items()
                    if live_table.get(record.parent_command_id) is not record.live]:
            del self._issued[key]
        overflow = len(self._issued) - _MAX_ISSUED // 2
        if overflow > 0:
            oldest = sorted(self._issued.items(), key=lambda item: item[1].issued_ns)
            for key, _ in oldest[:overflow]:
                del self._issued[key]


__all__ = ["ParentAuthorizationService"]
