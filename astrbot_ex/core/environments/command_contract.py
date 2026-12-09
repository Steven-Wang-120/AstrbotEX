"""B03 contracts for parent authorization, deadlines and segment intent records.

Importing this module never imports ROS. It depends on the standard library only, so
plugins, tests and the framework can import the contract without the ROS runtime
installed and without pulling in the ROS adapter or the plugin facade.

The contract is deliberately narrow for this step: it types and validates one
controlled goal, it derives stable identities, and it records segment intent through
a seam. It does not issue real authorizations, persist segments, or dispatch
anything; production wiring is expected to keep refusing until those pieces exist.

Honest boundaries (contract v2, R5):

* The module-private seal below is *not* an in-process security boundary. Any code
  that can read module globals can forge it. Real authorization depends on the
  framework's verification seam in the next step and on re-checking the
  authorization immediately before every actual send. The test doubles used here
  are not a formal authorization close-out. The audit test that scans this package
  for ``_issue_for_framework`` is a reviewable control, not a security guarantee.
* ``segment_already_recorded`` means "this segment is already recorded and this step
  cannot safely reuse the original operation". It does *not* mean deduplication is
  done: reusing the original goal id needs the segment store and the recovery path.
* A segment store must restore from the binding metadata kept in the record
  (``endpoint_topic`` / ``interface_type`` / ``binding_generation``). Looking up the
  port id's *current* endpoint is not a valid restore: a rebind may change the
  endpoint while the environment generation stays the same.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import re
import time
import uuid
from array import array
from concurrent.futures import Future, TimeoutError as FutureTimeout
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, NoReturn, Protocol, TYPE_CHECKING

if TYPE_CHECKING:
    from ..actions.segments import StoredSegment, SegmentReview, SegmentCursor, SegmentPage, SegmentStoreHealth

SCHEMA_VERSION = "b03.segment-intent.v2"

#: Every schema version this build can read. A v1 row is *not* silently upgraded: it
#: is recognised as unsupported so the store can keep the file and fail recovery
#: closed instead of inventing the three v2 fields.
SUPPORTED_SCHEMA_VERSIONS = ("b03.segment-intent.v2",)
LEGACY_SCHEMA_VERSIONS = ("b03.segment-intent.v1",)

#: R1: the only digest scheme this contract accepts; it is reproducible because the
#: canonical JSON is a pure function of the goal's declared fields.
PAYLOAD_HASH_SCHEME = "canonical-json-v1"

#: R1: deeper payloads are refused instead of recursing without a bound.
MAX_PAYLOAD_DEPTH = 64

SUBMIT_REJECTED_PREFIX = "submit_rejected:"

#: Closed error-code set from the frozen contract §2.6 plus the v2 additions. The
#: only open family is ``submit_rejected:<legacy reason>``, produced by the facade
#: after step 14.
_ERROR_CODES = frozenset((
    "invalid_contract_request",
    "invalid_contract_seams",
    "invalid_port_direction",
    "port_not_bound",
    "missing_parent_authorization",
    "invalid_parent_authorization",
    "authorization_expired",
    "session_mismatch",
    "deadline_session_mismatch",
    "missing_segment_id",
    "invalid_segment_id",
    "missing_goal",
    "invalid_goal_type",
    "goal_type_unavailable",
    "goal_not_serializable",
    "goal_copy_failed",
    "missing_deadline",
    "deadline_not_finite",
    "deadline_expired",
    "authorization_owner_mismatch",
    "authorization_generation_mismatch",
    "authorization_verifier_unwired",
    "authorization_not_verified",
    # Step 2 (real parent authorization): the facade-facing scope, the send permit and
    # the controlled-port policy. The first two legacy codes stay in the closed set for
    # callers that still name them; step 10 itself no longer produces them.
    "authorization_scope_mismatch",
    "authorization_parent_not_live",
    "authorization_resource_mismatch",
    "controlled_port_unauthorized",
    "controlled_action_undeclared",
    "controlled_legacy_bypass",
    "send_permit_unwired",
    "send_permit_revoked",
    "authorization_unregistered",
    "segment_deadline_expired",
    "segment_reference_unavailable",
    "segment_store_unwired",
    "segment_store_write_failed",
    "segment_store_invalid_decision",
    "segment_already_recorded",
    "segment_identity_conflict",
))

_SEGMENT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}")

_ID_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "https://astrbotex.local/b03/command-contract/v1")

#: R3: the closed set of segment-store outcomes.
_SEGMENT_OUTCOMES = frozenset(("created", "existing", "conflict"))

# Module-private seal. Only _issue_for_framework can stamp it, and only an instance
# carrying both this seal and a matching derived authorization id is trusted. This is
# a reviewable control, not a security boundary: module globals are readable in Python.
_MINTED = object()
_TRUSTED_ISSUER = object()


class CommandContractError(Exception):
    """A controlled goal was rejected; ``code`` is always one of the closed contract codes."""

    __slots__ = ("code", "field_name", "detail")

    def __init__(self, code: str, field_name: str = "", detail: str = "") -> None:
        if not isinstance(code, str) or not (
                code in _ERROR_CODES or code.startswith(SUBMIT_REJECTED_PREFIX)):
            raise ValueError(f"unknown command-contract error code: {code!r}")
        self.code = code
        self.field_name = field_name if isinstance(field_name, str) else str(field_name)
        self.detail = detail if isinstance(detail, str) else str(detail)
        super().__init__(code)

    def __str__(self) -> str:
        head = f"{self.code} ({self.field_name})" if self.field_name else self.code
        return f"{head}: {self.detail}" if self.detail else head


def _reject(code: str, field_name: str, detail: str) -> NoReturn:
    raise CommandContractError(code, field_name, detail)


def _require_text(value: Any, field_name: str, code: str) -> str:
    if not isinstance(value, str) or not value:
        _reject(code, field_name, "a nonempty string is required")
    return value


#: Step 2: every authorization field that is content-addressed, in dataclass order.
#: ``authorization_id`` is the address itself and ``_minted`` is the seal, so neither
#: can be part of the digest material.
_AUTHORIZATION_MATERIAL_FIELDS = (
    "parent_command_id",
    "owner_id",
    "generation",
    # v2 (CONTRACT_V1_REVIEWED section 2): the trusted task identity sits in the same
    # identity group as owner/generation, so it is content-addressed with them.
    "task_id",
    "facade_owner_id",
    "port_id",
    "endpoint_topic",
    "interface_type",
    "environment_generation",
    "binding_generation",
    "resources",
    "expires_monotonic_ns",
    "session_id",
)


def _derive_authorization_id(parent_command_id: str, owner_id: str, generation: int,
                             task_id: str,
                             facade_owner_id: str, port_id: str, endpoint_topic: str,
                             interface_type: str, environment_generation: int,
                             binding_generation: int, resources: tuple[str, ...],
                             expires_monotonic_ns: int, session_id: str) -> str:
    """Content address of *all* authorization fields; tampering any field is detectable.

    Two groups keep the address readable in review: the parent/plugin identity (now
    including the trusted ``task_id``) and the facade/port binding, then the resource
    set, the expiry and the session.
    """
    material = json.dumps([
        [parent_command_id, owner_id, generation, task_id],
        [facade_owner_id, port_id, endpoint_topic, interface_type,
         environment_generation, binding_generation],
        list(resources),
        expires_monotonic_ns, session_id,
    ], ensure_ascii=False, separators=(",", ":"))
    return uuid.uuid5(_ID_NAMESPACE, material).hex


@dataclass(frozen=True, slots=True)
class ParentAuthorization:
    """Read-only parent authorization reference for framework verification.

    Instances are only trusted when minted by this module: the private ``_minted``
    field is excluded from equality and repr. Direct construction, dicts, booleans,
    strings and lookalike objects all fail validation with
    ``invalid_parent_authorization``.

    Step 2 keeps three identities apart on purpose (none may impersonate another):

    * ``owner_id``/``generation`` are the plugin owner and its plugin generation;
    * ``facade_owner_id`` is the ROS facade instance that requested the authorization;
    * ``environment_generation`` is the environment's generation and
      ``binding_generation`` is the port binding's, which a rebind can bump alone.
    """

    authorization_id: str
    parent_command_id: str
    owner_id: str
    generation: int
    #: v2: the trusted task identity taken from the framework's TrustedContext, never
    #: from caller data. Required, so a missing value is a construction error.
    task_id: str
    facade_owner_id: str
    port_id: str
    endpoint_topic: str
    interface_type: str
    environment_generation: int
    binding_generation: int
    resources: tuple[str, ...]
    expires_monotonic_ns: int
    session_id: str
    _minted: Any = field(default=None, repr=False, compare=False)


def _require_authorization_generation(value: Any, field_name: str) -> int:
    """A nonnegative integer generation; ``True``/``False`` are not generations."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        _reject("invalid_parent_authorization", field_name,
                f"{field_name} must be a nonnegative integer")
    return value


def _issue_for_framework(*, parent_command_id: str, owner_id: str, generation: int,
                         task_id: str,
                         facade_owner_id: str, port_id: str, endpoint_topic: str,
                         interface_type: str, environment_generation: int,
                         binding_generation: int, resources: tuple[str, ...],
                         expires_monotonic_ns: int,
                         session_id: str) -> ParentAuthorization:
    """Private minter for the framework wiring.

    Kept under a private name on purpose: this step exposes no public issuance
    capability. This factory alone does not grant execution authority.
    Private names are not a security boundary; the package audit test only keeps
    accidental references visible in review.
    """
    parent = _require_text(parent_command_id, "parent_command_id",
                           "invalid_parent_authorization")
    owner = _require_text(owner_id, "owner_id", "invalid_parent_authorization")
    plugin_generation = _require_authorization_generation(generation, "generation")
    # v2: the trusted task identity is minted from framework state only. An empty or
    # non-string value is refused here rather than defaulted, so a caller that forgets
    # it cannot obtain an authorization at all.
    task = _require_text(task_id, "task_id", "invalid_parent_authorization")
    facade = _require_text(facade_owner_id, "facade_owner_id", "invalid_parent_authorization")
    port = _require_text(port_id, "port_id", "invalid_parent_authorization")
    endpoint = _require_text(endpoint_topic, "endpoint_topic", "invalid_parent_authorization")
    interface = _require_text(interface_type, "interface_type", "invalid_parent_authorization")
    environment_generation = _require_authorization_generation(
        environment_generation, "environment_generation")
    binding_generation = _require_authorization_generation(
        binding_generation, "binding_generation")
    if isinstance(expires_monotonic_ns, bool) or not isinstance(expires_monotonic_ns, int):
        _reject("invalid_parent_authorization", "expires_monotonic_ns",
                "expires_monotonic_ns must be an integer monotonic_ns")
    session = _require_text(session_id, "session_id", "invalid_parent_authorization")
    if isinstance(resources, (str, bytes)) or not isinstance(resources, (tuple, list)):
        _reject("invalid_parent_authorization", "resources",
                "resources must be a sequence of nonempty strings")
    sealed = tuple(resources)
    if not sealed or any(not isinstance(item, str) or not item for item in sealed):
        _reject("invalid_parent_authorization", "resources",
                "resources must be a nonempty sequence of nonempty strings")
    return ParentAuthorization(
        authorization_id=_derive_authorization_id(
            parent, owner, plugin_generation, task, facade, port, endpoint, interface,
            environment_generation, binding_generation, sealed, expires_monotonic_ns,
            session),
        parent_command_id=parent,
        owner_id=owner,
        generation=plugin_generation,
        task_id=task,
        facade_owner_id=facade,
        port_id=port,
        endpoint_topic=endpoint,
        interface_type=interface,
        environment_generation=environment_generation,
        binding_generation=binding_generation,
        resources=sealed,
        expires_monotonic_ns=expires_monotonic_ns,
        session_id=session,
        _minted=_MINTED,
    )


def issue_trusted_parent_authorization(*, parent_command_id: str, owner_id: str,
                                       generation: int, task_id: str,
                                       facade_owner_id: str, port_id: str,
                                       endpoint_topic: str, interface_type: str,
                                       environment_generation: int, binding_generation: int,
                                       resources: tuple[str, ...],
                                       expires_monotonic_ns: int, session_id: str,
                                       _issuer: object = None) -> ParentAuthorization:
    """Reserved issuance entry; callers without the framework token are refused.

    The module-private issuer token is not a Python security boundary. Real authority
    still requires the framework verifier. Passing an ordinary truthy value (a
    boolean switch, a number, a string) is rejected exactly like calling with no
    token at all.
    """
    if _issuer is not _TRUSTED_ISSUER:
        _reject("invalid_parent_authorization", "parent_authorization",
                "trusted issuance is reserved for the framework; external callers cannot mint")
    return _issue_for_framework(parent_command_id=parent_command_id, owner_id=owner_id,
                                generation=generation, task_id=task_id,
                                facade_owner_id=facade_owner_id,
                                port_id=port_id, endpoint_topic=endpoint_topic,
                                interface_type=interface_type,
                                environment_generation=environment_generation,
                                binding_generation=binding_generation,
                                resources=resources,
                                expires_monotonic_ns=expires_monotonic_ns,
                                session_id=session_id)


@dataclass(frozen=True, slots=True)
class Deadline:
    """Absolute deadline on the monotonic clock of one session.

    ``monotonic_ns`` is intentionally not validated in the constructor: every
    rejection must surface as a ``CommandContractError`` from validation instead.
    A hardware ``duration_ms`` is not a timeout and ``response_timeout_sec`` is not
    a deadline; neither may be used here.
    """

    monotonic_ns: int
    session_id: str


@dataclass(frozen=True, slots=True)
class ControlledGoalRequest:
    """Plugin-built request; every field defaults to None so a missing field is rejected."""

    parent_authorization: Any = None
    segment_id: Any = None
    goal: Any = None
    deadline: Any = None


@dataclass(frozen=True, slots=True)
class VerificationDecision:
    """Outcome of an authorization verification; ``verified`` must be exactly True."""

    verified: bool
    reason: str = ""


@dataclass(frozen=True, slots=True)
class PortFacts:
    """Port snapshot handed to the issuer, so the actions layer never reaches for the port.

    ``controlled_actions`` is the *declared* allow-list of this port as
    ``(action_id, resources)`` pairs; the issuer still has to check the parent command's
    real ``held_resources`` against it. A port that declares nothing yields ``()``.
    """

    port_id: str
    facade_owner_id: str
    endpoint_topic: str
    interface_type: str
    environment_generation: int
    binding_generation: int
    controlled_actions: tuple[tuple[str, tuple[str, ...]], ...]


@dataclass(frozen=True, slots=True)
class ControlledSendFacts:
    """One-shot facts for the pre-send guard, read on the native callback thread.

    Everything here is already in memory: the guard must not touch the ledger, the
    database or a port lock while it decides. There is deliberately **no** ``now``
    field — the caller's clock is not trusted, so the guard reads its own clock inside
    the critical section. The two ``deadline_*`` fields are the ones frozen into the
    segment record, so a caller cannot extend the deadline by passing a later one.
    """

    authorization: ParentAuthorization
    port_id: str
    facade_owner_id: str
    endpoint_topic: str
    interface_type: str
    environment_generation: int
    binding_generation: int
    deadline_monotonic_ns: int
    deadline_session_id: str


class AuthorizationVerifier(Protocol):
    """Step 2: trusted execution-framework wiring implements this seam.

    Contract v2 R5: a verifier that returns anything other than a
    ``VerificationDecision`` with ``verified is True`` is treated as not verified.
    The keywords name the *observed* binding facts so the verifier can compare them
    with the registered parent command instead of trusting the authorization alone.
    """

    def verify(self, authorization: ParentAuthorization, *, port_id: str,
               facade_owner_id: str, generation: int, endpoint_topic: str,
               interface_type: str, binding_generation: int,
               now_monotonic_ns: int) -> VerificationDecision: ...


class SendPermitRejected(Exception):
    """A send guard's *refusal protocol*: the guard says it did not run the send.

    The exception type alone is never evidence that no native goal was created. A guard
    is supposed to raise it before calling ``send()``, but a native call that raises a
    same-shaped error, or a guard that violates its own protocol after entering the
    write, produces the identical type. The client therefore decides the terminal state
    from its own evidence -- whether the native submission was entered
    (``_CommandPort`` checks its ``_submitted_at`` stamp): entered means ``unknown`` and
    the binding keeps blocking retries; only a refusal with no entry is a confirmed
    ``rejected``. ``code`` is one of the closed contract codes.
    """

    __slots__ = ("code", "reason")

    def __init__(self, code: str, reason: str = "") -> None:
        self.code = code if isinstance(code, str) else str(code)
        self.reason = reason if isinstance(reason, str) else str(reason)
        super().__init__(self.code, self.reason)

    def __str__(self) -> str:
        return f"{self.code}: {self.reason}" if self.reason else self.code


class SendGuard(Protocol):
    """Step 2: re-check the authorization *and* perform the send in one critical section.

    Returning a permit and sending afterwards leaves a window in which the parent can
    be cancelled, so the guard owns the send: it re-verifies against live dispatcher
    state and only then calls ``send()``. Any refusal raises ``SendPermitRejected``.
    """

    def execute_send(self, facts: ControlledSendFacts, send: Callable[[], Any]) -> Any: ...


class SegmentIntentStore(Protocol):
    """The segment store implements this seam; failures must raise.

    R3: the store answers with a ``SegmentIntentDecision`` so an already recorded
    segment can be expressed instead of being silently re-sent. A store that cannot
    write raises; the contract turns that into ``segment_store_write_failed``.

    v2 (CONTRACT_V1_REVIEWED section 3): every method returns a ``Future``. This is an
    explicit change from the previous synchronous ``record_intent``. The caller must
    wait for it *outside* the port, dispatcher and ROS lane locks, and must treat a
    wait timeout as "unknown, possibly committed" rather than "not committed".
    """

    def record_intent(self, record: SegmentIntentRecord) -> "Future[SegmentIntentDecision]": ...
    def get_segment(self, *, parent_command_id: str, segment_id: str) -> Future[StoredSegment | None]: ...
    def list_all(self, *, limit: int = 100, cursor: SegmentCursor | None = None) -> Future[SegmentPage]: ...
    def list_pending(self, *, limit: int = 100, cursor: SegmentCursor | None = None) -> Future[SegmentPage]: ...
    def list_for_parent(self, *, parent_command_id: str, limit: int = 100,
                        cursor: SegmentCursor | None = None) -> Future[SegmentPage]: ...
    def record_outcome(self, *, parent_command_id: str, segment_id: str, outcome: str,
                       reason: str, expected_revision: int, at_monotonic_ns: int) -> Future[StoredSegment]: ...
    def record_attempt(self, *, parent_command_id: str, segment_id: str, kind: str,
                       expected_revision: int, at_monotonic_ns: int) -> Future[StoredSegment]: ...
    def record_void(self, *, parent_command_id: str, segment_id: str, reason: str,
                    expected_revision: int, at_monotonic_ns: int) -> Future[StoredSegment]: ...
    def record_review(self, *, parent_command_id: str, segment_id: str, goal_id: str,
                      verdict: str, basis: str, operator: str, source: str,
                      expected_revision: int, at_monotonic_ns: int) -> Future[SegmentReview]: ...
    @property
    def health(self) -> SegmentStoreHealth: ...
    def close(self, *, timeout: float = 10.0) -> None: ...


class FrameworkRecoveryDisposition(Protocol):
    def confirm_terminal(self, *, segment: StoredSegment, disposition: str,
                         evidence_kind: str, evidence_ref: str, operator: str,
                         expected_revision: int) -> Future[StoredSegment]: ...
    def void(self, *, segment: StoredSegment, reason: str, operator: str,
             expected_revision: int) -> Future[StoredSegment]: ...



@dataclass(frozen=True, slots=True)
class CommandContractSeams:
    """Everything the contract needs from the world; empty by default, so it refuses.

    ``send_guard`` keeps its original fifth position and defaults to None so positional
    call keeps working; an unwired guard is a refusal at send time, never a pass.
    """

    session_id: str | None = None
    verifier: AuthorizationVerifier | None = None
    segment_store: SegmentIntentStore | None = None
    clock_ns: Callable[[], int] = time.monotonic_ns
    #: v2: how long validation may wait for the store's Future. The wait happens
    #: outside every runtime lock (see validate_controlled_goal step 13). A timeout is
    #: *not* evidence that nothing was committed.
    send_guard: SendGuard | None = None
    segment_store_timeout: float = 5.0


#: R6: contract field order, which is also ``to_dict()`` order. ``environment_generation``
#: is the environment's generation; ``binding_generation`` is the port binding's, and a
#: rebind may change the latter while the former stays the same.
_RECORD_FIELDS = (
    "schema_version",
    "parent_command_id",
    "segment_id",
    "goal_id",
    "port_id",
    "endpoint_topic",
    "interface_type",
    "owner_id",
    "environment_generation",
    "binding_generation",
    "deadline_monotonic_ns",
    "deadline_session_id",
    "recorded_monotonic_ns",
    "payload_hash",
    "payload_hash_scheme",
    "goal_payload_type",
    # v2 (CONTRACT_V1_REVIEWED section 2): appended, the first sixteen keep their order.
    "owner_generation",
    "task_id",
    "canonical_payload_json",
)
_RECORD_TEXT_FIELDS = ("schema_version", "parent_command_id", "segment_id", "goal_id",
                       "port_id", "endpoint_topic", "interface_type", "owner_id",
                       "deadline_session_id", "payload_hash", "payload_hash_scheme",
                       "goal_payload_type", "task_id", "canonical_payload_json")
_RECORD_INT_FIELDS = ("environment_generation", "binding_generation",
                      "deadline_monotonic_ns", "recorded_monotonic_ns",
                      "owner_generation")


@dataclass(frozen=True, slots=True)
class SegmentIntentRecord:
    """What the segment store persists before a controlled goal may ever be sent.

    The fields above are the contract fields, in contract order. They carry the
    binding that was effective at validation time so a restore never has to ask the
    port for its *current* endpoint.

    v2 appends three fields::

    * ``owner_generation`` -- the plugin generation, so a restore can rebuild the
      ``OwnerBinding(owner, generation)`` pair the ledger uses and verify it;
    * ``task_id`` -- the trusted task identity, content-addressed into the parent
      authorization, so the segment can be reconciled with the parent ledger row;
    * ``canonical_payload_json`` -- the canonical goal text itself. This is the entity
      of the fixed parameters; ``payload_hash`` is only its digest. It is required so
      a restart can verify the recorded parameters byte for byte. Decoding them back
      into a live goal object is *not* required for querying or cancelling by the
      original UUID, and is not part of this frozen interface.
    """

    schema_version: str
    parent_command_id: str
    segment_id: str
    goal_id: str
    port_id: str
    endpoint_topic: str
    interface_type: str
    owner_id: str
    environment_generation: int
    binding_generation: int
    deadline_monotonic_ns: int
    deadline_session_id: str
    recorded_monotonic_ns: int
    payload_hash: str
    payload_hash_scheme: str = PAYLOAD_HASH_SCHEME
    goal_payload_type: str = ""
    owner_generation: int = -1
    task_id: str = ""
    canonical_payload_json: str = ""

    def __post_init__(self) -> None:
        """Refuse the v2 sentinels: an incomplete record must never look like a v2 one.

        The three v2 fields carry defaults only because Python requires defaulted
        fields to come last; the values below are *not* usable placeholders. A caller
        that forgets one gets a construction error here rather than a record that
        silently claims to be complete.
        """
        if self.owner_generation < 0:
            raise ValueError(
                "SegmentIntentRecord.owner_generation is required in v2 and must be "
                "a nonnegative plugin generation")
        if not isinstance(self.task_id, str) or not self.task_id:
            raise ValueError("SegmentIntentRecord.task_id is required in v2")
        if not isinstance(self.canonical_payload_json, str) or not self.canonical_payload_json:
            raise ValueError(
                "SegmentIntentRecord.canonical_payload_json is required in v2")

    def to_dict(self) -> dict[str, Any]:
        return {name: getattr(self, name) for name in _RECORD_FIELDS}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SegmentIntentRecord:
        if not isinstance(data, Mapping):
            raise TypeError("SegmentIntentRecord.from_dict requires a mapping")
        unknown = set(data) - set(_RECORD_FIELDS)
        if unknown:
            raise ValueError(f"unexpected SegmentIntentRecord fields: {sorted(unknown)}")
        missing = [name for name in _RECORD_FIELDS if name not in data]
        if missing:
            raise ValueError(f"missing SegmentIntentRecord fields: {missing}")
        values = {name: data[name] for name in _RECORD_FIELDS}
        if values["schema_version"] not in SUPPORTED_SCHEMA_VERSIONS:
            raise ValueError(
                f"unsupported SegmentIntentRecord schema_version: "
                f"{values['schema_version']!r}")
        for name in _RECORD_TEXT_FIELDS:
            if not isinstance(values[name], str):
                raise ValueError(f"SegmentIntentRecord.{name} must be a string")
        for name in _RECORD_INT_FIELDS:
            value = values[name]
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError(f"SegmentIntentRecord.{name} must be an integer")
        if values["payload_hash_scheme"] != PAYLOAD_HASH_SCHEME:
            raise ValueError(
                f"unsupported payload_hash_scheme: {values['payload_hash_scheme']!r}")
        if not values["task_id"]:
            raise ValueError("SegmentIntentRecord.task_id must be nonempty")
        if not values["canonical_payload_json"]:
            raise ValueError("SegmentIntentRecord.canonical_payload_json must be nonempty")
        if values["owner_generation"] < 0:
            raise ValueError(
                "SegmentIntentRecord.owner_generation must be a nonnegative integer")
        return cls(**values)


@dataclass(frozen=True, slots=True)
class SegmentIntentDecision:
    """R3: what the store reports for one recorded intent; ``outcome`` is a closed set."""

    outcome: str
    record: SegmentIntentRecord
    reason: str = ""


def _goal_type_name(goal: Any) -> str:
    cls = type(goal)
    return f"{cls.__module__}.{cls.__qualname__}"


def _message_field_names(value: Any) -> list[str] | None:
    """Declared field names of a message-like object, or None when it is opaque.

    ROS messages are expanded through ``get_fields_and_field_types()``; plain
    objects fall back to ``__slots__`` and then ``__dict__``. Everything else is not
    serialisable under R1.
    """
    getter = getattr(value, "get_fields_and_field_types", None)
    if callable(getter):
        try:
            declared = getter()
        except Exception:
            declared = None
        if isinstance(declared, Mapping):
            return [str(name) for name in declared]
    names: list[str] = []
    for cls in type(value).__mro__:
        slots = cls.__dict__.get("__slots__")
        if isinstance(slots, str):
            names.append(slots)
        elif isinstance(slots, (tuple, list)):
            names.extend(item for item in slots if isinstance(item, str))
    try:
        attributes = vars(value)
    except TypeError:
        attributes = {}
    names.extend(attributes)
    names = [name for name in names if name not in ('__dict__', '__weakref__')]
    return list(dict.fromkeys(names)) if names else None


def _canonical_value(value: Any, depth: int, seen: set[int]) -> Any:
    """R1: one deterministic JSON value; refuses anything that cannot be reproduced."""
    if depth > MAX_PAYLOAD_DEPTH:
        _reject("goal_not_serializable", "goal",
                f"the goal payload nests deeper than {MAX_PAYLOAD_DEPTH} levels")
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            _reject("goal_not_serializable", "goal",
                    f"the goal payload carries a non-finite float: {value!r}")
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"$bytes": bytes(value).hex()}
    if isinstance(value, array):
        return {"$array": {"typecode": value.typecode,
                            "items": _canonical_value(value.tolist(), depth + 1, seen)}}
    if isinstance(value, (list, tuple)):
        marker = id(value)
        if marker in seen:
            _reject("goal_not_serializable", "goal", "the goal payload contains a cycle")
        seen.add(marker)
        try:
            return [_canonical_value(item, depth + 1, seen) for item in value]
        finally:
            seen.discard(marker)
    if isinstance(value, Mapping):
        marker = id(value)
        if marker in seen:
            _reject("goal_not_serializable", "goal", "the goal payload contains a cycle")
        for key in value:
            if not isinstance(key, str):
                _reject("goal_not_serializable", "goal",
                        "mapping keys in the goal payload must be strings")
        seen.add(marker)
        try:
            # Tag mappings as well as bytes/messages, so literal keys cannot
            # impersonate the serializer's reserved representations.
            return {"$mapping": [[key, _canonical_value(value[key], depth + 1, seen)]
                                  for key in sorted(value)]}
        finally:
            seen.discard(marker)
    if isinstance(value, (set, frozenset)):
        _reject("goal_not_serializable", "goal",
                "sets are unordered and cannot be hashed reproducibly")
    if isinstance(value, complex):
        _reject("goal_not_serializable", "goal", "complex numbers are not serialisable")
    if callable(value):
        _reject("goal_not_serializable", "goal",
                f"callables are not serialisable: {_goal_type_name(value)}")
    return _canonical_message(value, depth, seen)


def _canonical_message(value: Any, depth: int, seen: set[int]) -> dict[str, Any]:
    """R1: expand a message-like object as ``{"__type__": name, "fields": {...}}``."""
    names = _message_field_names(value)
    if names is None:
        _reject("goal_not_serializable", "goal",
                f"object of type {_goal_type_name(value)} has no readable fields")
    marker = id(value)
    if marker in seen:
        _reject("goal_not_serializable", "goal", "the goal payload contains a cycle")
    seen.add(marker)
    try:
        fields: dict[str, Any] = {}
        for name in names:
            try:
                field_value = getattr(value, name)
            except Exception as exc:
                _reject("goal_not_serializable", "goal",
                        f"field {name!r} of {_goal_type_name(value)} is not readable: "
                        f"{type(exc).__name__}: {exc}")
            fields[name] = _canonical_value(field_value, depth + 1, seen)
        return {"__type__": _goal_type_name(value), "fields": fields}
    finally:
        seen.discard(marker)


def _canonical_root(goal: Any) -> dict[str, Any]:
    """R1: the root node always carries the goal type, so type changes change the digest."""
    type_name = _goal_type_name(goal)
    if isinstance(goal, Mapping):
        return {"__type__": type_name,
                "fields": _canonical_value(goal, 0, set())}
    if isinstance(goal, (list, tuple, array)):
        return {"__type__": type_name,
                "fields": {"$items": _canonical_value(goal, 0, set())}}
    if isinstance(goal, (bytes, bytearray, memoryview, float, int, str, bool)) or goal is None:
        return {"__type__": type_name,
                "fields": {"$value": _canonical_value(goal, 0, set())}}
    return {"__type__": type_name,
            "fields": _canonical_message(goal, 0, set())["fields"]}


def canonical_goal_payload(goal: Any, expected_goal_type: Any) -> tuple[str, str]:
    """R1: ``(canonical_json, sha256_hex)`` for one goal, reproducible across processes.

    The root is ``{"__type__": "<module>.<qualname>", "fields": {...}}``: the type is
    part of the digest. Mapping keys are sorted, sequences keep their order, ``bytes``
    become ``{"$bytes": <hex>}``, non-finite floats are refused, and opaque values,
    cycles or payloads deeper than ``MAX_PAYLOAD_DEPTH`` raise
    ``goal_not_serializable``. The identity fallback of the first contract is gone.
    """
    if expected_goal_type is None or not isinstance(expected_goal_type, type):
        _reject("goal_type_unavailable", "expected_goal_type",
                "the port exposes no Goal type to validate against")
    if not isinstance(goal, expected_goal_type):
        _reject("invalid_goal_type", "goal",
                f"goal must be {expected_goal_type.__module__}."
                f"{expected_goal_type.__qualname__}")
    try:
        payload = _canonical_root(goal)
        text = json.dumps(payload, sort_keys=True, separators=(",", ":"),
                          ensure_ascii=False, allow_nan=False)
        encoded = text.encode("utf-8")
    except CommandContractError:
        raise
    except RecursionError:
        _reject("goal_not_serializable", "goal", "the goal payload is too deeply nested")
    except Exception as exc:
        _reject("goal_not_serializable", "goal",
                f"the goal payload cannot be encoded: {type(exc).__name__}: {exc}")
    return text, hashlib.sha256(encoded).hexdigest()


class ControlledGoalRef:
    """Registration evidence that delegates live state to the real operation (R4).

    Never claims server acceptance or a physical stop by itself: ``server_reply``
    distinguishes "no reply yet" from "rejected", and ``physical_stop_confirmed`` is
    always False. ``snapshot()`` is based on ``self.operation.snapshot()`` when the
    operation exposes one.
    """

    __slots__ = ("operation_id", "goal_id", "segment_id", "parent_command_id", "state",
                 "physical_stop_confirmed", "already_recorded", "operation")

    def __init__(self, operation_id: str, goal_id: str, segment_id: str,
                 parent_command_id: str, state: str = "queued",
                 physical_stop_confirmed: bool = False, already_recorded: bool = False,
                 operation: Any = None) -> None:
        self.operation_id = operation_id
        self.goal_id = goal_id
        self.segment_id = segment_id
        self.parent_command_id = parent_command_id
        self.state = state
        self.physical_stop_confirmed = physical_stop_confirmed
        self.already_recorded = already_recorded
        self.operation = operation

    def __repr__(self) -> str:
        return (f"ControlledGoalRef(operation_id={self.operation_id!r}, "
                f"goal_id={self.goal_id!r}, segment_id={self.segment_id!r})")

    def __eq__(self, other: Any) -> bool:
        if not isinstance(other, ControlledGoalRef):
            return NotImplemented
        return (self.operation_id, self.goal_id, self.segment_id,
                self.parent_command_id, self.state, self.physical_stop_confirmed,
                self.already_recorded) == (
                    other.operation_id, other.goal_id, other.segment_id,
                    other.parent_command_id, other.state, other.physical_stop_confirmed,
                    other.already_recorded)

    def __hash__(self) -> int:
        return hash((self.operation_id, self.goal_id, self.segment_id,
                     self.parent_command_id))

    @property
    def accepted_by_server(self) -> bool:
        """True only when the operation reports an explicit server acceptance (R4)."""
        return bool(getattr(self.operation, "accepted", False))

    def _operation(self) -> Any:
        if self.operation is None:
            raise RuntimeError("the controlled goal ref has no operation to delegate to")
        return self.operation

    def snapshot(self) -> dict[str, Any]:
        operation = self.operation
        base: dict[str, Any] = {}
        taker = getattr(operation, "snapshot", None)
        if callable(taker):
            taken = taker()
            if isinstance(taken, Mapping):
                base = dict(taken)
            else:
                raise RuntimeError("the operation returned an invalid snapshot")

        def observed(name, default=None):
            # The operation's locked snapshot is authoritative. Reading the
            # attributes again after that lock is released can combine two states.
            return base[name] if name in base else getattr(operation, name, default)

        accepted = observed("accepted")
        server_reply = ("none" if accepted is None
                        else ("accepted" if bool(accepted) else "rejected"))
        base.update({
            "operation_id": self.operation_id,
            "goal_id": self.goal_id,
            "segment_id": self.segment_id,
            "parent_command_id": self.parent_command_id,
            "already_recorded": self.already_recorded,
            "server_reply": server_reply,
            "accepted": accepted,
            "accepted_by_server": bool(accepted),
            "result_status": observed("result_status"),
            "cancel_state": observed("cancel_state"),
            "feedback_count": observed("feedback_count"),
            "state": observed("state", self.state),
            "done": observed("done"),
            "physical_stop_confirmed": False,
        })
        return base

    def result(self, *args: Any, **kwargs: Any) -> Any:
        return self._operation().result(*args, **kwargs)

    def take_feedback(self, *args: Any, **kwargs: Any) -> Any:
        return self._operation().take_feedback(*args, **kwargs)

    def take_stamped_feedback(self):
        return self._operation().take_stamped_feedback()

    def cancel(self, *args: Any, **kwargs: Any) -> Any:
        return self._operation().cancel(*args, **kwargs)


@dataclass(frozen=True, slots=True)
class ValidatedControlledGoal:
    """The only thing a facade may enqueue: derived identities plus the recorded intent.

    ``owned_goal`` is the deep copy that was digested and recorded; it is the object
    that must be enqueued as-is. Callers must not read ``request.goal`` again (R2).
    """

    goal_id: str
    segment_id: str
    parent_command_id: str
    record: SegmentIntentRecord
    goal: Any = None
    deadline: Deadline | None = None
    owned_goal: Any = None
    already_recorded: bool = False
    authorization: ParentAuthorization | None = None

    def snapshot(self) -> dict[str, Any]:
        owned = self.owned_goal if self.owned_goal is not None else self.goal
        return {
            "goal_id": self.goal_id,
            "segment_id": self.segment_id,
            "parent_command_id": self.parent_command_id,
            "goal_type": None if owned is None else _goal_type_name(owned),
            "goal_payload_type": self.record.goal_payload_type,
            "already_recorded": self.already_recorded,
            "record": self.record.to_dict(),
        }


def segment_identity(parent_command_id: str, segment_id: str) -> tuple[str, str]:
    """Stable identity pair a goal id is derived from; never a persistence claim."""
    parent = _require_text(parent_command_id, "parent_command_id", "invalid_segment_id")
    segment = _require_text(segment_id, "segment_id", "invalid_segment_id")
    return (parent, segment)


def derive_goal_id(parent_command_id: str, segment_id: str) -> str:
    """Derive the goal id from the stable segment identity; callers cannot supply it.

    Pure ``uuid5`` derivation: equal inputs always produce the same 32 lowercase hex
    characters. It is not durability evidence — the segment store still has to save
    the intent before anything is sent.
    """
    parent, segment = segment_identity(parent_command_id, segment_id)
    return uuid.uuid5(_ID_NAMESPACE, f"{parent}\x00{segment}").hex


def _sealed_authorization(authorization: Any) -> bool:
    """True only for an instance this module minted and whose fields are unchanged."""
    if type(authorization) is not ParentAuthorization or authorization._minted is not _MINTED:
        return False
    try:
        expected = _derive_authorization_id(
            authorization.parent_command_id, authorization.owner_id,
            authorization.generation, authorization.task_id,
            authorization.facade_owner_id,
            authorization.port_id, authorization.endpoint_topic,
            authorization.interface_type, authorization.environment_generation,
            authorization.binding_generation, authorization.resources,
            authorization.expires_monotonic_ns, authorization.session_id)
    except (TypeError, ValueError):
        return False
    return authorization.authorization_id == expected


def _read_clock(seams: CommandContractSeams) -> int:
    """Read the injected monotonic clock once per validation; never the wall clock."""
    clock = seams.clock_ns
    if not callable(clock):
        _reject("deadline_not_finite", "clock_ns",
                "the command contract clock must be callable")
    try:
        value = clock()
    except Exception as exc:
        _reject("deadline_not_finite", "clock_ns",
                f"the command contract clock failed: {type(exc).__name__}: {exc}")
    if isinstance(value, bool) or not isinstance(value, int):
        _reject("deadline_not_finite", "clock_ns",
                "the command contract clock must return an integer monotonic_ns")
    return value


def _require_binding_text(value: Any, field_name: str) -> str:
    """R6: the effective binding facts must be concrete; a missing binding is not bound."""
    if not isinstance(value, str) or not value:
        _reject("port_not_bound", field_name,
                "the port exposes no effective binding to record")
    if field_name == "endpoint_topic" and not value.startswith("/"):
        _reject("port_not_bound", field_name,
                "the effective endpoint must be an absolute resolved name")
    return value


def _require_binding_generation(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        _reject("port_not_bound", "binding_generation",
                "the port exposes no effective binding generation to record")
    return value


#: The fields that define one segment's identity. A repeat that agrees on all of them
#: is the *same* intent (a legitimate ``existing``); anything else is a conflict.
#: ``recorded_monotonic_ns`` is deliberately absent: it records *when* the row was
#: written and necessarily differs on a retry.
_SEGMENT_IMMUTABLE_FIELDS = (
    "schema_version",
    "payload_hash_scheme",
    "goal_payload_type",
    "goal_id",
    "payload_hash",
    "canonical_payload_json",
    "parent_command_id",
    "segment_id",
    "port_id",
    "endpoint_topic",
    "interface_type",
    "owner_id",
    "owner_generation",
    "task_id",
    "environment_generation",
    "binding_generation",
    "deadline_monotonic_ns",
    "deadline_session_id",
)


def _same_segment_identity(stored: SegmentIntentRecord,
                           record: SegmentIntentRecord) -> bool:
    """True when ``stored`` and ``record`` describe the very same segment intent."""
    return all(getattr(stored, name) == getattr(record, name)
               for name in _SEGMENT_IMMUTABLE_FIELDS)


def _accept_segment_decision(decision: Any, record: SegmentIntentRecord,
                             *, already_recorded: bool = False) -> None:
    """R3: accept a well-formed decision; refuse everything else.

    v2 (CONTRACT_V1_REVIEWED section 2/3): an ``existing`` decision that agrees on the
    full immutable identity is *accepted* here and reported to the facade, which then
    either reuses the live operation or refuses with ``segment_reference_unavailable``.
    This function itself never queues anything; the facade is the only enqueue path.
    """
    if not isinstance(decision, SegmentIntentDecision):
        _reject("segment_store_invalid_decision", "segment_store",
                "the segment store must return a SegmentIntentDecision")
    outcome = decision.outcome
    if not isinstance(outcome, str) or outcome not in _SEGMENT_OUTCOMES:
        _reject("segment_store_invalid_decision", "segment_store",
                f"unknown segment store outcome: {outcome!r}")
    stored = decision.record
    if not isinstance(stored, SegmentIntentRecord):
        _reject("segment_store_invalid_decision", "segment_store",
                "the segment store decision carries no SegmentIntentRecord")
    if outcome == "created":
        if stored != record:
            _reject("segment_store_invalid_decision", "segment_store",
                    "the segment store reported created but returned a different record")
        return
    if outcome == "existing":
        if not _same_segment_identity(stored, record):
            _reject("segment_identity_conflict", "segment_id",
                    "the existing record has a different identity, payload or binding")
        if not already_recorded:
            _reject("segment_store_invalid_decision", "segment_store",
                    "the store reported existing but the caller did not mark it")
        # Accepted: the facade decides between reusing a live operation and refusing
        # with segment_reference_unavailable. No enqueue happens in this function.
        return
    _reject("segment_identity_conflict", "segment_id",
            f"the segment store reported a conflict: {decision.reason}")


def validate_controlled_goal(request: Any, *, port_id: str, facade_owner_id: str,
                             generation: int, expected_goal_type: Any,
                             seams: CommandContractSeams, endpoint_topic: str,
                             interface_type: str,
                             binding_generation: int) -> ValidatedControlledGoal:
    """Validate one controlled goal in the frozen §2.6 order, then record its intent.

    Steps 1 and 4-13 of the contract live here; the port direction, binding and
    enqueue steps (2, 3, 14) belong to the facade, which owns the port object. The
    effective binding metadata (``endpoint_topic`` / ``interface_type`` /
    ``binding_generation``) is required so the record can be restored without asking
    the port for its current endpoint (R6). Every rejection is a
    ``CommandContractError`` and no rejection enqueues anything.
    """
    # Step 1: only the contract request type is accepted (never a dict or a bare goal).
    if not isinstance(request, ControlledGoalRequest):
        _reject("invalid_contract_request", "request",
                f"ControlledGoalRequest required, got {type(request).__name__}")
    # R5: a wrong seam object is a contract error, not a TypeError leaking out.
    if not isinstance(seams, CommandContractSeams):
        _reject("invalid_contract_seams", "seams",
                "seams must be a CommandContractSeams instance")

    # Step 3 data: the effective binding must exist before anything else is trusted.
    endpoint = _require_binding_text(endpoint_topic, "endpoint_topic")
    interface = _require_binding_text(interface_type, "interface_type")
    binding_gen = _require_binding_generation(binding_generation)

    # Step 4: an authorization must exist and must have been minted by this module.
    authorization = request.parent_authorization
    if authorization is None:
        _reject("missing_parent_authorization", "parent_authorization",
                "the request carries no parent authorization")
    if not _sealed_authorization(authorization):
        _reject("invalid_parent_authorization", "parent_authorization",
                "the parent authorization was not minted by the framework")

    now = _read_clock(seams)

    # Step 5: the authorization must not be expired on the monotonic clock.
    if authorization.expires_monotonic_ns <= now:
        _reject("authorization_expired", "expires_monotonic_ns",
                f"authorization expired at {authorization.expires_monotonic_ns}, now {now}")

    # Step 6: seam, authorization and deadline must agree on one nonempty session.
    session = seams.session_id
    if not isinstance(session, str) or not session:
        _reject("session_mismatch", "session_id",
                "the command contract seams carry no session id")
    if authorization.session_id != session:
        _reject("session_mismatch", "session_id",
                "the authorization session differs from the seam session")
    deadline = request.deadline
    if isinstance(deadline, Deadline) and deadline.session_id != session:
        _reject("deadline_session_mismatch", "deadline.session_id",
                "the deadline session differs from the seam session")

    # Step 7: the segment id is the stable half of the goal identity.
    segment_id = request.segment_id
    if segment_id is None or segment_id == "":
        _reject("missing_segment_id", "segment_id", "the request carries no segment id")
    if not isinstance(segment_id, str) or _SEGMENT_ID.fullmatch(segment_id) is None:
        _reject("invalid_segment_id", "segment_id",
                "segment id must match [A-Za-z0-9][A-Za-z0-9_.:-]{0,63}")

    # Step 8: the goal must exist and be an instance of the port's declared Goal type.
    goal = request.goal
    if goal is None:
        _reject("missing_goal", "goal", "the request carries no goal")
    if expected_goal_type is None or not isinstance(expected_goal_type, type):
        _reject("goal_type_unavailable", "expected_goal_type",
                "the port exposes no Goal type to validate against")
    if not isinstance(goal, expected_goal_type):
        _reject("invalid_goal_type", "goal",
                f"goal must be {expected_goal_type.__module__}."
                f"{expected_goal_type.__qualname__}")

    # R2: digest and record must share one exclusive copy, taken immediately after the
    # type check; the caller's object is never read again.
    try:
        owned_goal = copy.deepcopy(goal)
    except Exception as exc:
        _reject("goal_copy_failed", "goal",
                f"the goal could not be copied for exclusive ownership: "
                f"{type(exc).__name__}: {exc}")

    # Step 9: the deadline is an absolute integer monotonic_ns in this same session.
    if deadline is None:
        _reject("missing_deadline", "deadline", "the request carries no deadline")
    if not isinstance(deadline, Deadline):
        _reject("deadline_not_finite", "deadline", "the deadline must be a Deadline instance")
    deadline_ns = deadline.monotonic_ns
    if isinstance(deadline_ns, bool) or not isinstance(deadline_ns, int):
        _reject("deadline_not_finite", "deadline.monotonic_ns",
                "the deadline must be an integer monotonic_ns")
    if deadline.session_id != session:
        _reject("deadline_session_mismatch", "deadline.session_id",
                "the deadline session differs from the seam session")
    if deadline_ns <= now:
        _reject("deadline_expired", "deadline.monotonic_ns",
                f"deadline {deadline_ns} is not later than now {now}")

    # Step 10: the authorization must belong to *this* ROS facade instance and this
    # environment generation. It deliberately does not compare the plugin owner here:
    # ``facade_owner_id`` is the facade's own random instance id, not an OwnerBinding,
    # so using it as the plugin owner would let one identity impersonate the other.
    # The plugin owner/generation is checked by the verifier against the real registry.
    if not isinstance(facade_owner_id, str) or authorization.facade_owner_id != facade_owner_id:
        _reject("authorization_scope_mismatch", "facade_owner_id",
                "the authorization was issued for a different facade instance")
    if (isinstance(generation, bool) or not isinstance(generation, int)
            or authorization.environment_generation != generation):
        _reject("authorization_scope_mismatch", "environment_generation",
                "the authorization environment generation differs from the port's")

    # Step 11: a wired verifier must verify; an unwired verifier never passes. The
    # observed binding facts travel with the call so the verifier can compare them with
    # the registered parent command rather than trusting the authorization's copy.
    verifier = seams.verifier
    if verifier is None:
        _reject("authorization_verifier_unwired", "verifier",
                "no AuthorizationVerifier is wired into the command contract seams")
    try:
        decision = verifier.verify(authorization, port_id=port_id,
                                   facade_owner_id=facade_owner_id,
                                   generation=generation, endpoint_topic=endpoint,
                                   interface_type=interface,
                                   binding_generation=binding_gen,
                                   now_monotonic_ns=now)
    except Exception as exc:
        _reject("authorization_not_verified", "verifier",
                f"the verifier failed: {type(exc).__name__}: {exc}")
    if not isinstance(decision, VerificationDecision) or decision.verified is not True:
        reason = decision.reason if isinstance(decision, VerificationDecision) else ""
        _reject("authorization_not_verified", "verifier",
                reason or "the verifier did not verify this authorization")

    # Step 12: an unwired segment store never passes either.
    segment_store = seams.segment_store
    if segment_store is None:
        _reject("segment_store_unwired", "segment_store",
                "no SegmentIntentStore is wired into the command contract seams")

    # Step 13: the digest is reproducible, the intent is recorded first, and a failed
    # or malformed write must never look like success.
    #
    # v2: the canonical text is kept, not discarded. It is the entity of the fixed
    # parameters; the hash alone cannot reproduce them byte for byte.
    canonical_text, payload_hash = canonical_goal_payload(owned_goal, expected_goal_type)
    goal_id = derive_goal_id(authorization.parent_command_id, segment_id)
    record = SegmentIntentRecord(
        schema_version=SCHEMA_VERSION,
        parent_command_id=authorization.parent_command_id,
        segment_id=segment_id,
        goal_id=goal_id,
        port_id=port_id,
        endpoint_topic=endpoint,
        interface_type=interface,
        owner_id=authorization.owner_id,
        environment_generation=generation,
        binding_generation=binding_gen,
        deadline_monotonic_ns=deadline_ns,
        deadline_session_id=deadline.session_id,
        recorded_monotonic_ns=now,
        payload_hash=payload_hash,
        payload_hash_scheme=PAYLOAD_HASH_SCHEME,
        goal_payload_type=_goal_type_name(owned_goal),
        owner_generation=authorization.generation,
        task_id=authorization.task_id,
        canonical_payload_json=canonical_text,
    )
    decision = _await_segment_intent(segment_store, record, seams)
    _accept_segment_decision(decision, record, already_recorded=True)

    return ValidatedControlledGoal(goal_id=goal_id, segment_id=segment_id,
                                   parent_command_id=authorization.parent_command_id,
                                   record=record, goal=owned_goal, deadline=deadline,
                                   owned_goal=owned_goal,
                                   already_recorded=(decision.outcome == "existing"),
                                   authorization=authorization)


def _await_segment_intent(segment_store: Any, record: SegmentIntentRecord,
                          seams: CommandContractSeams) -> SegmentIntentDecision:
    """Wait for the store's Future and map every failure to a contract error.

    Step 13 runs *outside* the port, dispatcher and ROS lane locks (the facade calls
    this from its lock-free phase), so blocking here is allowed. What is not allowed
    is mistaking a timeout for "nothing was written": the writer may have committed
    and lost the reply. The error text says so, and the goal id stays derived from
    ``(parent_command_id, segment_id)`` so a retry cannot mint a replacement UUID.
    """
    timeout = seams.segment_store_timeout
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
        _reject("invalid_contract_seams", "segment_store_timeout",
                "segment_store_timeout must be a positive number")
    try:
        future = segment_store.record_intent(record)
    except Exception as exc:
        _reject("segment_store_write_failed", "segment_store",
                f"segment intent was not recorded: {type(exc).__name__}: {exc}")
    if not isinstance(future, Future):
        # A bare decision (the old synchronous shape) is not a completed write.
        _reject("segment_store_invalid_decision", "segment_store",
                "the segment store must return a Future, not a decision")
    try:
        decision = future.result(timeout)
    except FutureTimeout:
        late = getattr(segment_store, "_refuse_late_intent", None)
        if late is not None:
            future.add_done_callback(lambda done: late(record, done))
        _reject("segment_store_write_failed", "segment_store",
                "the segment write did not complete within the wait timeout; it may "
                "still have been committed, so the same goal id must be reused and no "
                "replacement id may be minted")
    except Exception as exc:
        _reject("segment_store_write_failed", "segment_store",
                f"segment intent was not recorded: {type(exc).__name__}: {exc}")
    return decision


__all__ = [
    "SCHEMA_VERSION",
    "PAYLOAD_HASH_SCHEME",
    "CommandContractError",
    "ParentAuthorization",
    "PortFacts",
    "ControlledSendFacts",
    "issue_trusted_parent_authorization",
    "canonical_goal_payload",
    "Deadline",
    "ControlledGoalRequest",
    "AuthorizationVerifier",
    "SendGuard",
    "SendPermitRejected",
    "SegmentIntentStore",
    "SegmentIntentDecision",
    "SegmentIntentRecord",
    "VerificationDecision",
    "CommandContractSeams",
    "ValidatedControlledGoal",
    "ControlledGoalRef",
    "derive_goal_id",
    "segment_identity",
    "validate_controlled_goal",
]
