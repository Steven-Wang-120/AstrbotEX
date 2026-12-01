"""Framework-only terminal snapshot records.

A terminal snapshot is the immutable record of what the EX trunk could see at the
moment it committed a parent terminal status. ``ActionLedger`` writes it inside
the *same* ``BEGIN IMMEDIATE`` transaction as the terminal status and its event,
so a snapshot can never exist without its terminal state and can never be
observed half-written.

Boundaries this module deliberately keeps:

* **No cross-layer import.** Ledger and snapshot records stay in ``actions``, and
  the dependency direction in this tree is ``decision -> actions``. Snapshot
  payloads are therefore plain JSON strings, never ``ObservationEnvelope``
  instances -- ``decision/models.py`` and the generated ``contracts.py`` each
  define an ``ObservationEnvelope`` that is structurally identical but a distinct
  class, so instances do not interchange.
* **No judgement.** A snapshot records the ages it was handed. It does not decide
  whether an observation is fresh; freshness stays in
  ``ActionDispatcher._observations_fresh``. Recording a stale age is the point:
  a failure terminal must record what was available, not wait for better data.
* **No permission.** A snapshot is not a stop proof. Its existence does not
  release resources, does not open the send gate, and does not authorize motion.
  ``FrameworkRecoveryDispositionService`` still re-checks the parent's committed
  positive stop proof before any disposition is recorded.
* **Never blocks.** Freezing is pure in-memory work. It performs no I/O, takes no
  lock of its own and cannot wait on a sensor, a database or a future.
"""

from __future__ import annotations

import json
import math
import uuid
from dataclasses import dataclass
from itertools import islice
from typing import Any, Callable, Iterable, Mapping

from .models import MAX_ID_LEN, measure_json_budget, reject, ErrorCode

#: Hard bounds. Snapshots are bounded durable facts, not a log.
MAX_OBSERVATIONS = 256
MAX_MISSING_SOURCES = 64
MAX_IDENTITY_FIELDS = 24
MAX_FIELDS_JSON = 8192
MAX_TEXT = 512

SNAPSHOT_SCHEMA_VERSION = 2

#: ``missing_reason`` vocabulary. A failure terminal must always be recordable, so
#: an unknown token is refused rather than silently stored.
MISSING_REASONS = frozenset({
    "",
    "no_context_installed",
    "no_observations_declared",
    "observations_unavailable",
    "observation_freeze_failed",
    "restart_recovery",
    "target_reference_mismatch",
})


class SnapshotError(ValueError):
    """Invalid snapshot facts. Always raised before any transaction starts."""


def _bounded_text(value: Any, name: str, limit: int = MAX_TEXT) -> str:
    if type(value) is not str or not value or len(value) > limit:
        raise SnapshotError(f"invalid {name}")
    return value


def _finite_ms(value: Any, name: str) -> float:
    if type(value) not in (int, float) or isinstance(value, bool) or not math.isfinite(value) or value < 0:
        raise SnapshotError(f"invalid {name}")
    return float(value)


@dataclass(frozen=True, slots=True)
class SnapshotObservation:
    """One observation reference frozen at capture time."""

    source: str
    topic: str
    fields_json: str
    received_ns: int
    #: Age the framework was told when it installed the context.
    age_ms: float
    #: Age recomputed at capture, using the same arithmetic as the freshness
    #: check but recorded as a fact rather than used as a decision.
    age_at_capture_ms: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "topic": self.topic,
            "fields": json.loads(self.fields_json),
            "received_ns": self.received_ns,
            "age_ms": self.age_ms,
            "age_at_capture_ms": self.age_at_capture_ms,
        }


@dataclass(frozen=True, slots=True)
class SnapshotTargetRef:
    segment_id: str
    goal_id: str
    owner_id: str
    owner_generation: int
    task_id: str
    outcome: str = ""
    requires_reconciliation: bool = False

    def to_dict(self):
        return {name:getattr(self,name) for name in self.__dataclass_fields__}


@dataclass(frozen=True, slots=True)
class TerminalSnapshotFacts:
    """Bounded caller-frozen memory facts, captured before the SQL transaction."""

    observed_monotonic_ns: int
    observations: tuple[SnapshotObservation, ...] = ()
    missing_sources: tuple[str, ...] = ()
    missing_reason: str = ""
    identity: tuple[tuple[str, str], ...] = ()
    target_refs: tuple[SnapshotTargetRef, ...] = ()

    def encode(self) -> dict[str, Any]:
        """Plain JSON form of every fact this snapshot carries."""
        return {
            "observed_monotonic_ns": self.observed_monotonic_ns,
            "observations": [item.to_dict() for item in self.observations],
            "missing_sources": list(self.missing_sources),
            "missing_reason": self.missing_reason,
            "identity": dict(self.identity),
            "targets": [item.to_dict() for item in self.target_refs],
        }

    @property
    def digest(self) -> str:
        """Stable content digest; two freezes of the same view compare equal."""
        return json.dumps(self.encode(), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


@dataclass(frozen=True, slots=True)
class TerminalSnapshot:
    """A committed snapshot row, as read back from the ledger."""

    snapshot_id: str
    command_id: str
    status: str
    event_seq: int
    observed_monotonic_ns: int
    recorded_monotonic_ns: int
    observations: tuple[SnapshotObservation, ...]
    missing_sources: tuple[str, ...]
    missing_reason: str
    identity: tuple[tuple[str, str], ...]
    schema_version: int = SNAPSHOT_SCHEMA_VERSION
    target_refs: tuple[SnapshotTargetRef, ...] = ()

    @property
    def identity_dict(self) -> dict[str, str]:
        return dict(self.identity)

    @property
    def complete(self) -> bool:
        """Observation capture has no known omissions; freshness is separate."""
        return bool(self.observations) and not self.missing_sources and not self.missing_reason


def freeze_observations(context: Any, *, now_ns: int) -> tuple[tuple[SnapshotObservation, ...], tuple[str, ...], str]:
    """Freeze the observation references carried by a trusted context.

    Never raises: a terminal status must be recordable even when the context is
    missing or malformed. Whatever cannot be preserved is reported through
    ``missing_sources`` / ``missing_reason`` instead of aborting the report.
    """
    if type(now_ns) is not int or now_ns <= 0:
        raise SnapshotError("invalid capture timestamp")
    raw = getattr(context, "observations", None)
    if raw is None:
        reason = "no_context_installed" if context is None else "no_observations_declared"
        return (), (), reason
    try:
        items = list(islice(iter(raw),MAX_OBSERVATIONS+1))
    except Exception:
        return (), ("context",), "observation_freeze_failed"
    frozen: list[SnapshotObservation] = []
    missing: list[str] = []
    for item in items[:MAX_OBSERVATIONS]:
        try:
            source = _bounded_text(getattr(item, "source"), "observation source")
            topic = _bounded_text(getattr(item, "topic"), "observation topic")
            fields_json = getattr(item, "fields_json")
            if type(fields_json) is not str or len(fields_json) > MAX_FIELDS_JSON:
                raise SnapshotError("invalid observation fields")
            # Payload must stay bounded JSON we can re-serialise verbatim.
            parsed = json.loads(fields_json)
            if not isinstance(parsed, dict):
                raise SnapshotError("observation fields must be an object")
            received_ns = getattr(item, "received_ns")
            if type(received_ns) is not int or received_ns < 0:
                raise SnapshotError("invalid observation receive time")
            age_ms = _finite_ms(getattr(item, "age_ms"), "observation age")
            elapsed_ms = max(0, now_ns - received_ns) / 1_000_000
            frozen.append(SnapshotObservation(source, topic, fields_json, received_ns,
                                              age_ms, age_ms + elapsed_ms))
        except Exception:
            try:
                missing.append(str(getattr(item, "source"))[:MAX_ID_LEN])
            except Exception:
                missing.append("observation")
    if len(items) > MAX_OBSERVATIONS:
        missing.append("observations_truncated")
    reason = "" if frozen else ("observation_freeze_failed" if missing else "no_observations_declared")
    return tuple(frozen), tuple(missing[:MAX_MISSING_SOURCES]), reason


def freeze_terminal_facts(context: Any, *, now_ns: int,
                          identity: Mapping[str, str] | None = None,
                          missing_reason: str = "",
                          target_refs: tuple[SnapshotTargetRef, ...] = ()) -> TerminalSnapshotFacts:
    """Build validated facts. Pure: no I/O, no locks, no waiting."""
    observations, missing, reason = freeze_observations(context, now_ns=now_ns)
    if missing_reason:
        reason = missing_reason
    frozen_identity: list[tuple[str, str]] = []
    for key, value in sorted((identity or {}).items()):
        frozen_identity.append((_bounded_text(key, "identity key"), _bounded_text(value, "identity value")))
    facts = TerminalSnapshotFacts(int(now_ns), observations, missing, reason, tuple(frozen_identity),target_refs)
    validate_facts(facts)
    return facts


def validate_facts(facts: TerminalSnapshotFacts) -> None:
    """Validate before any transaction. A bad payload must never reach SQLite.

    Raising here surfaces as an ordinary ``ValueError`` to the caller. Had the
    payload reached SQLite instead, ``ActionLedger._run`` would latch ``_fault``
    permanently on ``sqlite3.Error`` and the whole ledger would need rebuilding.
    """
    if not isinstance(facts, TerminalSnapshotFacts):
        raise SnapshotError("terminal snapshot facts required")
    if type(facts.observed_monotonic_ns) is not int or facts.observed_monotonic_ns <= 0:
        raise SnapshotError("invalid observed timestamp")
    if not isinstance(facts.observations, tuple) or len(facts.observations) > MAX_OBSERVATIONS:
        raise SnapshotError("invalid observation tuple")
    for item in facts.observations:
        if not isinstance(item, SnapshotObservation):
            raise SnapshotError("invalid observation record")
        _bounded_text(item.source, "observation source")
        _bounded_text(item.topic, "observation topic")
        if type(item.fields_json) is not str or len(item.fields_json) > MAX_FIELDS_JSON:
            raise SnapshotError("invalid observation fields")
        if type(item.received_ns) is not int or item.received_ns < 0:
            raise SnapshotError("invalid observation receive time")
        _finite_ms(item.age_ms, "observation age")
        _finite_ms(item.age_at_capture_ms, "observation capture age")
    if not isinstance(facts.missing_sources, tuple) or len(facts.missing_sources) > MAX_MISSING_SOURCES:
        raise SnapshotError("invalid missing sources")
    for source in facts.missing_sources:
        _bounded_text(source, "missing source")
    if facts.missing_reason not in MISSING_REASONS:
        raise SnapshotError(f"unknown missing reason: {facts.missing_reason!r}")
    if not isinstance(facts.identity, tuple) or len(facts.identity) > MAX_IDENTITY_FIELDS:
        raise SnapshotError("invalid identity")
    for pair in facts.identity:
        if not isinstance(pair, tuple) or len(pair) != 2:
            raise SnapshotError("invalid identity pair")
        _bounded_text(pair[0], "identity key")
        _bounded_text(pair[1], "identity value")
    if len(dict(facts.identity))!=len(facts.identity): raise SnapshotError('duplicate identity key')
    if not isinstance(facts.target_refs,tuple) or len(facts.target_refs)>MAX_OBSERVATIONS:
        raise SnapshotError('invalid target references')
    seen=set()
    for ref in facts.target_refs:
        if not isinstance(ref,SnapshotTargetRef): raise SnapshotError('invalid target reference')
        for name in ('segment_id','goal_id','owner_id','task_id'):
            _bounded_text(getattr(ref,name),'target '+name)
        if type(ref.owner_generation) is not int or ref.owner_generation<0:
            raise SnapshotError('invalid target owner generation')
        if not isinstance(ref.outcome,str) or len(ref.outcome)>MAX_TEXT: raise SnapshotError('invalid target outcome')
        if type(ref.requires_reconciliation) is not bool: raise SnapshotError('invalid target restriction')
        if (ref.segment_id,ref.goal_id) in seen: raise SnapshotError('duplicate target reference')
        seen.add((ref.segment_id,ref.goal_id))
    # The whole encoded payload must fit the shared JSON validation budget.
    encoded = facts.encode()
    budget = measure_json_budget(encoded)
    if budget is not None:
        reject(budget, "terminal_snapshot", "terminal snapshot exceeds JSON validation budget")


def encode_row(facts: TerminalSnapshotFacts) -> tuple[str, str, str, str, str]:
    """Encode for storage: (observations_json, missing_sources_json, reason, identity_json)."""
    return (
        json.dumps([item.to_dict() for item in facts.observations],
                   sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False),
        json.dumps(list(facts.missing_sources), separators=(",", ":"), ensure_ascii=False),
        facts.missing_reason,
        json.dumps(dict(facts.identity), sort_keys=True, separators=(",", ":"), ensure_ascii=False),
        json.dumps([ref.to_dict() for ref in facts.target_refs],sort_keys=True,separators=(',',':')),
    )


def new_snapshot_id() -> str:
    return uuid.uuid4().hex


def _decode_observations(raw: str) -> tuple[SnapshotObservation, ...]:
    items = json.loads(raw)
    result = []
    for item in items:
        result.append(SnapshotObservation(
            item["source"], item["topic"],
            json.dumps(item["fields"], sort_keys=True, separators=(",", ":"), ensure_ascii=False),
            int(item["received_ns"]), float(item["age_ms"]), float(item["age_at_capture_ms"])))
    return tuple(result)


def decode_row(row: Iterable[Any]) -> TerminalSnapshot:
    command_id, snapshot_id, status, event_seq, observed_ns, recorded_ns, schema_version, \
        observations_json, missing_json, reason, identity_json, target_refs_json = row
    return TerminalSnapshot(
        snapshot_id=str(snapshot_id),
        command_id=str(command_id),
        status=str(status),
        event_seq=int(event_seq),
        observed_monotonic_ns=int(observed_ns),
        recorded_monotonic_ns=int(recorded_ns),
        observations=_decode_observations(observations_json),
        missing_sources=tuple(json.loads(missing_json)),
        missing_reason=str(reason),
        identity=tuple(sorted(dict(json.loads(identity_json)).items())),
        schema_version=int(schema_version),
        target_refs=tuple(SnapshotTargetRef(**item) for item in json.loads(target_refs_json)),
    )


#: Explicit column order shared by every read; keep in sync with the DDL.
SNAPSHOT_COLUMNS = (
    "command_id", "snapshot_id", "status", "event_seq", "observed_ns", "recorded_ns",
    "schema_version", "observations_json", "missing_sources_json", "missing_reason",
    "identity_json", "target_refs_json",
)


def terminal_snapshot_reader(ledger: Any, *, timeout: float | None = None) -> Callable[[str], Any]:
    """Adapt the ledger to the ``snapshot_reader`` seam of
    ``FrameworkRecoveryDispositionService``.

    The service calls ``reader(evidence_ref)`` and expects a future resolving to a
    mapping with the original identity. Only facts already committed in this
    ledger are returned; nothing is inferred or fabricated. The service still
    re-checks the parent's committed positive stop proof afterwards, so this
    adapter alone grants nothing.
    """

    def read(snapshot_id: str):
        if type(snapshot_id) is not str or not snapshot_id:
            raise SnapshotError("invalid snapshot reference")
        future = ledger.terminal_snapshot_by_id(snapshot_id)

        def adapt(done):
            snapshot = done.result()
            if snapshot is None:
                raise KeyError(snapshot_id)
            identity = snapshot.identity_dict
            result = {
                **identity,
                "snapshot_id": snapshot.snapshot_id,
                "parent_command_id": snapshot.command_id,
                "status": snapshot.status,
                "event_seq": snapshot.event_seq,
                "observed_ns": snapshot.observed_monotonic_ns,
                "recorded_ns": snapshot.recorded_monotonic_ns,
                "complete": snapshot.complete,
                "missing_reason": snapshot.missing_reason,
                "missing_sources": list(snapshot.missing_sources),
                "observations": [item.to_dict() for item in snapshot.observations],
                "targets": [ref.to_dict() for ref in snapshot.target_refs],
            }
            if 'owner_generation' in result: result['owner_generation']=int(result['owner_generation'])
            return result

        from concurrent.futures import Future

        adapted: Future = Future()

        def finish(done) -> None:
            if not adapted.set_running_or_notify_cancel(): return
            try:
                adapted.set_result(adapt(done))
            except BaseException as exc:  # noqa: BLE001 - propagate verbatim
                adapted.set_exception(exc)

        future.add_done_callback(finish)
        return adapted

    return read


__all__ = [
    "MAX_IDENTITY_FIELDS",
    "MAX_MISSING_SOURCES",
    "MAX_OBSERVATIONS",
    "MISSING_REASONS",
    "SNAPSHOT_COLUMNS",
    "SNAPSHOT_SCHEMA_VERSION",
    "SnapshotError",
    "SnapshotObservation",
    "TerminalSnapshot",
    "TerminalSnapshotFacts",
    "decode_row",
    "encode_row",
    "freeze_observations",
    "freeze_terminal_facts",
    "new_snapshot_id",
    "terminal_snapshot_reader",
    "validate_facts",
]


def _self_check() -> None:  # pragma: no cover - import-time invariant guard
    if len(SNAPSHOT_COLUMNS) != 12:
        raise RuntimeError("snapshot column list drifted")


_self_check()
