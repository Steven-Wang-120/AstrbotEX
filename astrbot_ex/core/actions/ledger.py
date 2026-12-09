"""Durable, no-replay action ledger. All SQLite access lives on one bounded writer thread."""

from __future__ import annotations

import json
import math
import queue
import sqlite3

from .history import HISTORY_LIMIT, install_command_history, prune_commands
import threading
import time
import uuid
from concurrent.futures import Future
from dataclasses import dataclass, field, replace
from itertools import groupby
from operator import itemgetter
from pathlib import Path
from typing import Any, Callable, TypeVar

from .models import (
    ActionCommand, ActionStatus, CommandOperation, ContractError, ErrorCode,
    LEGAL_TRANSITIONS, MAX_ID_LEN, MAX_SEQUENCE, TERMINAL_STATUSES, can_transition,
    measure_json_budget, reject, validate_stop_evidence, validate_stop_scope,
)
from .snapshots import (
    SNAPSHOT_COLUMNS, SNAPSHOT_SCHEMA_VERSION, TerminalSnapshot, TerminalSnapshotFacts,
    decode_row as decode_snapshot_row, encode_row as encode_snapshot_row,
    new_snapshot_id, validate_facts as validate_snapshot_facts, freeze_terminal_facts,
)

T = TypeVar("T")
try:
    CLOCK_EPOCH = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
except OSError:
    CLOCK_EPOCH = uuid.uuid4().hex


class LedgerClosed(RuntimeError):
    pass


class LedgerBusy(RuntimeError):
    pass


class LedgerFault(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class OwnerBinding:
    """Identity supplied by a trusted plugin binding, never by a report payload."""

    owner: str
    generation: int


@dataclass(frozen=True, slots=True, init=False)
class StopEvidence:
    """Positive structured evidence supplied by the bound plugin after safe stop."""

    command_id: str
    stopped: bool
    source: str
    reference: str
    _scope_json: str | None = field(repr=False)

    def __init__(self, command_id: str, stopped: bool, source: str, reference: str,
                 scope: dict[str, Any] | None = None) -> None:
        # Keep an immutable snapshot across asynchronous reports. Returning a
        # fresh dict below also prevents callers from changing stored bounds.
        if scope is not None:
            validate_stop_scope(scope)
        scope_json = (None if scope is None else json.dumps(
            scope, sort_keys=True, separators=(",", ":"), allow_nan=False))
        for name, value in (("command_id", command_id), ("stopped", stopped),
                            ("source", source), ("reference", reference),
                            ("_scope_json", scope_json)):
            object.__setattr__(self, name, value)

    @property
    def scope(self) -> dict[str, Any] | None:
        return None if self._scope_json is None else json.loads(self._scope_json)

    def to_dict(self) -> dict[str, Any]:
        result = {"stopped": self.stopped, "source": self.source, "reference": self.reference}
        if self._scope_json is not None:
            result["scope"] = self.scope
        return result


@dataclass(frozen=True, slots=True)
class LedgerHealth:
    admission_blocked: bool
    closed: bool
    faulted: bool
    sqlite_busy_errors: int = 0


@dataclass(frozen=True, slots=True)
class ActionSnapshot:
    command_id: str
    canonical_command: str
    status: str
    owner: str
    generation: int
    reason_code: str
    details_json: str
    event_seq: int
    held_resources: tuple[str, ...]

    @property
    def details(self) -> dict[str, Any]:
        return json.loads(self.details_json)


CommittedProgress = tuple[tuple[ActionSnapshot, ...], frozenset[str]]
_PROGRESS_LIMIT = 500


@dataclass(frozen=True, slots=True)
class Admission:
    snapshot: ActionSnapshot
    admitted_new: bool


@dataclass(frozen=True, slots=True)
class LedgerEvent:
    event_seq: int
    command_id: str
    status: str
    reason_code: str
    details_json: str
    acknowledged: bool
    event_id: str
    ex_session: str
    task_id: str
    goal_id: str
    goal_revision: int
    owner: str

    @property
    def complete(self) -> bool:
        """Old rows without trusted task metadata cannot form a B00 event."""
        return bool(self.task_id and self.event_id)

    @property
    def details(self) -> dict[str, Any]:
        return json.loads(self.details_json)

    def to_action_event(self):
        from .models import ActionEvent
        if not self.complete:
            raise ValueError("event lacks trusted task metadata")
        return ActionEvent(self.event_id, self.event_seq, self.ex_session,
                           self.task_id, self.goal_id, self.goal_revision,
                           self.command_id, self.owner, self.status,
                           self.reason_code, self.details)


class ActionLedger:
    """Admission is durable before callers may deliver; restoration never delivers.

    Do not call ``Future.result()`` while holding the runtime lock. A binding is
    obtained from the plugin manager's trusted caller context, not command data.
    """

    def __init__(self, path: str | Path, *, queue_size: int = 128, publish_progress: bool = False,
                 start_session: bool = False, segment_path: Path | None = None) -> None:
        if queue_size < 1:
            raise ValueError("queue_size must be positive")
        self._publish_progress = publish_progress
        self._start_session = start_session
        self._segment_path = segment_path
        self._committed_progress: CommittedProgress | None = None
        self._path = str(path)
        self._queue: queue.Queue[tuple[Callable[[sqlite3.Connection], Any], Future[Any]] | None] = queue.Queue(maxsize=queue_size)
        self._guard = threading.Lock()
        self._closed = False
        self._admission_blocked = False
        self._fault: BaseException | None = None
        self._sqlite_busy_errors = 0
        ready: Future[None] = Future()
        self._thread = threading.Thread(target=self._run, args=(ready,), name="action-ledger", daemon=True)
        self._thread.start()
        ready.result(timeout=15)

    def _run(self, ready: Future[None]) -> None:
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(self._path, timeout=5, isolation_level=None)
            # Admission must survive power loss before we permit a hardware command.
            # WAL avoids rewriting the main database and rollback journal per event.
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute("PRAGMA foreign_keys=ON")
            if self._segment_path is not None:
                conn.execute("ATTACH DATABASE ? AS segments_db", (str(self._segment_path),))
            self._initialize(conn)
            if self._start_session:
                conn.execute("BEGIN IMMEDIATE")
                prune_commands(conn, 0, self._segment_path is not None)
                conn.commit()
                conn.execute(f"""CREATE TEMP TRIGGER bound_action_events AFTER INSERT ON events
                    BEGIN DELETE FROM events WHERE event_seq <= (SELECT event_seq FROM events
                    ORDER BY event_seq DESC LIMIT 1 OFFSET {HISTORY_LIMIT}); END""")
            if self._publish_progress:
                self._refresh_progress(conn)
            ready.set_result(None)
            while True:
                item = self._queue.get()
                if item is None:
                    break
                operation, future = item
                if not future.set_running_or_notify_cancel():
                    continue
                try:
                    result = operation(conn)
                except sqlite3.Error as exc:
                    with self._guard:
                        # The standard sqlite3 API reports persistent contention
                        # after its busy timeout. Short waits resolved internally
                        # are included in latency, but produce no result code.
                        code = getattr(exc, "sqlite_errorcode", None)
                        # sqlite_errorcode and the named constants are absent on
                        # Python 3.10 (Humble). The primary SQLite codes are 5/6;
                        # older bindings expose only the standard lock messages.
                        contended = isinstance(code, int) and (code & 0xFF) in (5, 6)
                        if code is None and isinstance(exc, sqlite3.OperationalError):
                            message = str(exc).lower()
                            contended = message in ('database is locked', 'database table is locked',
                                                    'database schema is locked') or message.startswith(
                                                        ('database table is locked:', 'database schema is locked:'))
                        if contended:
                            self._sqlite_busy_errors += 1
                        self._fault = exc
                        self._admission_blocked = True
                    if conn.in_transaction:
                        conn.rollback()
                    future.set_exception(LedgerFault(str(exc)))
                    raise
                except Exception as exc:
                    if conn.in_transaction:
                        conn.rollback()
                    future.set_exception(exc)
                else:
                    future.set_result(result)
        except BaseException as exc:
            with self._guard:
                self._fault = exc
            if not ready.done():
                ready.set_exception(LedgerFault(str(exc)))
            while True:
                try:
                    pending = self._queue.get_nowait()
                except queue.Empty:
                    break
                if pending is not None:
                    future = pending[1]
                    if future.set_running_or_notify_cancel():
                        future.set_exception(LedgerFault(str(exc)))
        finally:
            if conn is not None:
                conn.close()

    @staticmethod
    def create_schema(conn: sqlite3.Connection) -> None:
        """Create every table and index. Purely additive; runs no recovery.

        Split out of :meth:`_initialize` so that legacy-database migration can add
        the current schema *without* also running the recovery transaction, which
        rewrites live statuses. ``tests/test_action_storage.py`` pins that rule:
        migrating a legacy file must not invent or change command status.
        """
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS commands (
                command_id TEXT PRIMARY KEY, canonical TEXT NOT NULL,
                owner TEXT NOT NULL, generation INTEGER NOT NULL,
                status TEXT NOT NULL, reason_code TEXT NOT NULL DEFAULT '',
                details_json TEXT NOT NULL DEFAULT '{}', event_seq INTEGER NOT NULL,
                task_id TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS resources (
                name TEXT PRIMARY KEY, command_id TEXT NOT NULL
                REFERENCES commands(command_id)
            );
            CREATE TABLE IF NOT EXISTS events (
                event_seq INTEGER PRIMARY KEY AUTOINCREMENT,
                command_id TEXT NOT NULL REFERENCES commands(command_id),
                status TEXT NOT NULL, reason_code TEXT NOT NULL,
                details_json TEXT NOT NULL, acknowledged INTEGER NOT NULL DEFAULT 0,
                event_id TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS stop_evidence (
                command_id TEXT PRIMARY KEY REFERENCES commands(command_id),
                source TEXT NOT NULL, reference TEXT NOT NULL, scope_json TEXT
            );
            CREATE TABLE IF NOT EXISTS terminal_snapshots (
                command_id TEXT PRIMARY KEY REFERENCES commands(command_id),
                snapshot_id TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL,
                event_seq INTEGER NOT NULL,
                observed_ns INTEGER NOT NULL,
                recorded_ns INTEGER NOT NULL,
                schema_version INTEGER NOT NULL,
                observations_json TEXT NOT NULL DEFAULT '[]',
                missing_sources_json TEXT NOT NULL DEFAULT '[]',
                missing_reason TEXT NOT NULL DEFAULT '',
                identity_json TEXT NOT NULL DEFAULT '{}',
                target_refs_json TEXT NOT NULL DEFAULT '[]'
            );
            CREATE INDEX IF NOT EXISTS events_command ON events(command_id, event_seq);
        """)

    @staticmethod
    def ensure_columns(conn: sqlite3.Connection) -> None:
        """Add columns introduced after the first shipped schema. Idempotent."""
        # Legacy rows have no trusted task identity: leave them explicitly incomplete.
        for table, column, ddl in (("commands", "task_id", "TEXT NOT NULL DEFAULT ''"),
                                   ("events", "recorded_ns", "INTEGER"),
                                   ("events", "clock_epoch", "TEXT"),
                                   ("events", "event_id", "TEXT NOT NULL DEFAULT ''"),
                                   ("stop_evidence", "scope_json", "TEXT"),
                                   ("terminal_snapshots", "target_refs_json", "TEXT NOT NULL DEFAULT '[]'")):
            columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
            if column not in columns:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")

    @staticmethod
    def _initialize(conn: sqlite3.Connection) -> None:
        ActionLedger.create_schema(conn)
        ActionLedger.ensure_columns(conn)
        # Recovery is one transaction: even an admission that was not delivered
        # becomes unknown and cannot be automatically dispatched after restart.
        conn.execute("BEGIN IMMEDIATE")
        try:
            install_command_history(conn)
            for (command_id,) in conn.execute(
                "SELECT command_id FROM commands WHERE status IN ('admitted','accepted','running') ORDER BY command_id"
            ).fetchall():
                facts=freeze_terminal_facts(None,now_ns=time.monotonic_ns(),missing_reason='restart_recovery')
                material=ActionLedger._prepare_snapshot(conn,command_id,facts,None,'{}')
                seq = ActionLedger._event(conn, command_id, ActionStatus.UNKNOWN, "resume_review", material[3])
                ActionLedger._insert_snapshot(conn,command_id,ActionStatus.UNKNOWN,seq,material)
                conn.execute("UPDATE commands SET status=?, reason_code=?, details_json=?, event_seq=? WHERE command_id=?",
                             (ActionStatus.UNKNOWN, "resume_review",material[3],seq,command_id))
            conn.commit()
        except BaseException:
            conn.rollback()
            raise

    @staticmethod
    def _prepare_snapshot(conn,command_id,facts,proof,encoded):
        canonical,owner,generation,task=conn.execute(
            'SELECT canonical,owner,generation,task_id FROM commands WHERE command_id=?',(command_id,)).fetchone()
        command=json.loads(canonical)['command']
        if facts is None: facts=freeze_terminal_facts(None,now_ns=time.monotonic_ns())
        protected={'parent_command_id','snapshot_id','status','event_seq','observed_ns','recorded_ns',
                   'owner','owner_id','owner_generation','task_id','stop_evidence_ref','business_goal_id'}
        identity={key:value for key,value in facts.identity if key not in protected}
        identity.update(parent_command_id=command_id,owner_id=owner,owner_generation=str(generation))
        if task: identity['task_id']=task
        if command.get('goal_id'): identity['business_goal_id']=command['goal_id']
        if proof is not None: identity['stop_evidence_ref']=proof.reference
        refs=tuple(ref for ref in facts.target_refs if ref.owner_id==owner
                   and ref.owner_generation==generation and ref.task_id==task)
        reason=facts.missing_reason if len(refs)==len(facts.target_refs) else 'target_reference_mismatch'
        facts=replace(facts,identity=tuple(sorted(identity.items())),target_refs=refs,missing_reason=reason)
        validate_snapshot_facts(facts)
        snapshot_id=new_snapshot_id()
        details=json.loads(encoded)
        details['terminal_snapshot_id']=snapshot_id
        return facts,snapshot_id,encode_snapshot_row(facts),json.dumps(details,sort_keys=True,separators=(',',':'))

    @staticmethod
    def _insert_snapshot(conn,command_id,status,seq,material):
        facts,snapshot_id,row,_=material
        conn.execute('INSERT INTO terminal_snapshots(command_id,snapshot_id,status,event_seq,'
                     'observed_ns,recorded_ns,schema_version,observations_json,missing_sources_json,'
                     'missing_reason,identity_json,target_refs_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                     (command_id,snapshot_id,status,seq,facts.observed_monotonic_ns,time.monotonic_ns(),
                      SNAPSHOT_SCHEMA_VERSION,*row))

    @staticmethod
    def _event(conn: sqlite3.Connection, command_id: str, status: str, reason: str,
               details: str) -> int:
        row = conn.execute(
            "SELECT canonical,task_id,owner FROM commands WHERE command_id=?",
            (command_id,),
        ).fetchone()
        if row is None:
            raise KeyError(command_id)
        canonical, task_id, owner = row
        event_id = uuid.uuid4().hex
        command_data = json.loads(canonical)["command"]
        next_seq = conn.execute(
            "SELECT COALESCE((SELECT seq FROM sqlite_sequence WHERE name='events'), 0) + 1"
        ).fetchone()[0]
        envelope = {
            "event_id": event_id,
            "event_seq": next_seq,
            "ex_session": command_data.get("ex_session", ""),
            "task_id": task_id,
            "goal_id": command_data.get("goal_id", ""),
            "goal_revision": command_data.get("goal_revision", 0),
            "command_id": command_id,
            "owner": owner,
            "status": status,
            "reason_code": reason,
            "details": json.loads(details),
        }
        budget = measure_json_budget(envelope)
        if budget is not None:
            reject(budget, "event", "durable event exceeds JSON validation budget")
        cursor = conn.execute(
            "INSERT INTO events(command_id,status,reason_code,details_json,event_id,recorded_ns,clock_epoch) VALUES (?,?,?,?,?,?,?)",
            (command_id, status, reason, details, event_id, time.monotonic_ns(), CLOCK_EPOCH),
        )
        return int(cursor.lastrowid)

    @staticmethod
    def _snapshot(conn: sqlite3.Connection, command_id: str) -> ActionSnapshot | None:
        row = conn.execute("SELECT command_id,canonical,status,owner,generation,reason_code,details_json,event_seq "
                           "FROM commands WHERE command_id=?", (command_id,)).fetchone()
        if row is None:
            return None
        held = tuple(name for (name,) in conn.execute(
            "SELECT name FROM resources WHERE command_id=? ORDER BY name", (command_id,)))
        return ActionSnapshot(*row, held)

    @staticmethod
    def _binding(snapshot: ActionSnapshot, binding: OwnerBinding) -> None:
        if snapshot.owner != binding.owner or snapshot.generation != binding.generation:
            reject(ErrorCode.OWNER_MISMATCH, "binding", "owner or plugin generation mismatch")

    @property
    def health(self) -> LedgerHealth:
        """Cached gate state; does not access or wait for SQLite."""
        with self._guard:
            return LedgerHealth(self._admission_blocked or self._fault is not None or self._closed,
                                self._closed, self._fault is not None, self._sqlite_busy_errors)

    @staticmethod
    def _valid_id(value: Any) -> bool:
        return type(value) is str and 0 < len(value) <= MAX_ID_LEN and bool(value.strip())

    @classmethod
    def _validate_binding(cls, binding: OwnerBinding) -> None:
        if (not isinstance(binding, OwnerBinding) or not cls._valid_id(binding.owner)
                or type(binding.generation) is not int or not 0 <= binding.generation <= MAX_SEQUENCE):
            raise ValueError("invalid owner binding")

    def _submit(self, operation: Callable[[sqlite3.Connection], T], *, admission: bool = False) -> Future[T]:
        future: Future[T] = Future()
        with self._guard:
            if self._fault is not None:
                raise LedgerFault(str(self._fault)) from self._fault
            if self._closed:
                raise LedgerClosed("ledger is closed")
            if admission and self._admission_blocked:
                raise LedgerBusy("admission blocked after writer queue saturation")
            try:
                self._queue.put_nowait((operation, future))
            except queue.Full as exc:
                self._admission_blocked = True
                raise LedgerBusy("ledger writer queue is full; admission blocked") from exc
        return future

    def _submit_command_change(self, operation: Callable[[sqlite3.Connection], T],
                               *, admission: bool = False) -> Future[T]:
        if not self._publish_progress:
            return self._submit(operation, admission=admission)

        def write(conn: sqlite3.Connection) -> T:
            before = conn.total_changes
            result = operation(conn)
            if conn.total_changes != before:
                self._refresh_progress(conn)
            return result

        return self._submit(write, admission=admission)

    def admit(self, command: ActionCommand, resources: tuple[str, ...] | list[str],
              binding: OwnerBinding, *, task_id: str) -> Future[Admission]:
        """Persist trusted task identity before the caller may deliver a command.

        ``task_id`` comes from the trusted goal context, never from command params.
        Canceling the queued Future prevents admission; once running, cancel()
        returns False and the outcome remains observable.
        """
        self._validate_binding(binding)
        if not self._valid_id(task_id):
            raise ValueError("trusted task_id is required")
        if not isinstance(command, ActionCommand) or not self._valid_id(command.command_id):
            raise ValueError("invalid command_id")
        data = command.to_dict()
        budget = measure_json_budget(data)
        if budget is not None:
            reject(budget, "command", "command exceeds JSON budget or is invalid")
        # Serialize before enqueue: neither the command nor nested params survive
        # as mutable references in the writer closure.
        frozen = json.loads(json.dumps(data, allow_nan=False))
        parsed = ActionCommand.parse(frozen)
        if parsed.owner != binding.owner or parsed.plugin_generation != binding.generation:
            reject(ErrorCode.OWNER_MISMATCH, "binding", "owner or plugin generation mismatch")
        for field in ("command_id", "ex_session", "goal_id", "decision_id", "owner", "action_id"):
            if not self._valid_id(frozen[field]):
                raise ValueError(f"invalid {field}")
        command_id = parsed.command_id
        owner, generation = binding.owner, binding.generation
        names = tuple(resources)
        if (len(names) > 256 or len(names) != len(set(names))
                or any(not self._valid_id(n) for n in names)):
            raise ValueError("invalid, excessive or repeated resource")
        if parsed.operation != CommandOperation.START and names:
            raise ValueError("only start may reserve resources")
        canonical = json.dumps({"command": frozen, "resources": sorted(names)}, sort_keys=True,
                               ensure_ascii=False, separators=(",", ":"), allow_nan=False)

        def work(conn: sqlite3.Connection) -> Admission:
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = self._snapshot(conn, command_id)
                if existing is not None:
                    stored_task = conn.execute("SELECT task_id FROM commands WHERE command_id=?", (command_id,)).fetchone()[0]
                    if existing.canonical_command != canonical or stored_task != task_id:
                        reject(ErrorCode.DUPLICATE_REQUEST_ID_CONFLICT, "command_id", "command_id reused with different payload")
                    self._binding(existing, OwnerBinding(owner, generation))
                    conn.commit()
                    return Admission(existing, False)
                for name in names:
                    holder = conn.execute("SELECT command_id FROM resources WHERE name=?", (name,)).fetchone()
                    if holder is not None:
                        reject(ErrorCode.RESOURCE_CONFLICT, "resources", f"{name!r} held by {holder[0]!r}")
                conn.execute("INSERT INTO commands(command_id,canonical,owner,generation,status,event_seq,task_id) VALUES (?,?,?,?,?,0,?)",
                             (command_id, canonical, owner, generation, ActionStatus.ADMITTED, task_id))
                for name in names:
                    conn.execute("INSERT INTO resources(name,command_id) VALUES (?,?)", (name, command_id))
                seq = self._event(conn, command_id, ActionStatus.ADMITTED, "", "{}")
                conn.execute("UPDATE commands SET event_seq=? WHERE command_id=?", (seq, command_id))
                snapshot = self._snapshot(conn, command_id)
                conn.commit()
                return Admission(snapshot, True)
            except BaseException:
                conn.rollback()
                raise
        return self._submit_command_change(work, admission=True)

    def report(self, command_id: str, binding: OwnerBinding, status: str,
               *, reason_code: str = "", details: dict[str, Any] | None = None,
               stop_evidence: StopEvidence | None = None,
               snapshot: "TerminalSnapshotFacts | None" = None) -> Future[ActionSnapshot]:
        self._validate_binding(binding)
        if not self._valid_id(command_id):
            raise ValueError("invalid command_id")
        if status not in LEGAL_TRANSITIONS:
            raise ValueError("unknown action status")
        payload = {} if details is None else details
        if not isinstance(payload, dict) or measure_json_budget(payload) is not None:
            raise ValueError("invalid report details")
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
        if "stop_evidence" in payload:
            raise ValueError("stop_evidence is reserved for trusted proof")
        if 'terminal_snapshot_id' in payload:
            raise ValueError('terminal_snapshot_id is reserved for framework commit')
        if not isinstance(reason_code, str) or len(reason_code) > MAX_ID_LEN:
            raise ValueError("invalid reason_code")
        proven_failure = status == ActionStatus.FAILED and stop_evidence is not None
        if status == ActionStatus.CANCELED or proven_failure:
            self._validate_stop(command_id, stop_evidence)
            payload = json.loads(encoded)
            payload["stop_evidence"] = stop_evidence.to_dict()
            encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        # Terminal snapshots are framework facts: validate before any transaction
        # so a malformed payload can never reach SQLite (which would latch the
        # ledger fault permanently) and so a non-terminal status can never be
        # mistaken for a captured terminal moment.
        # ``facts`` is bound here because the writer closure below reuses the name
        # ``snapshot`` for the returned ActionSnapshot.
        facts = snapshot
        if facts is not None:
            if status not in TERMINAL_STATUSES:
                raise ValueError("terminal snapshot requires a terminal status")
            validate_snapshot_facts(facts)

        def work(conn: sqlite3.Connection) -> ActionSnapshot:
            conn.execute("BEGIN IMMEDIATE")
            try:
                current = self._snapshot(conn, command_id)
                if current is None:
                    raise KeyError(command_id)
                self._binding(current, binding)
                if not can_transition(current.status, status):
                    reject(ErrorCode.ILLEGAL_TRANSITION, "status", f"{current.status} -> {status}")
                if current.status == status:
                    conn.commit()
                    return current
                if status == ActionStatus.CANCELED or proven_failure:
                    conn.execute("INSERT INTO stop_evidence(command_id,source,reference,scope_json) VALUES (?,?,?,?)",
                                 (command_id, stop_evidence.source, stop_evidence.reference, stop_evidence._scope_json))
                material=(self._prepare_snapshot(conn,command_id,facts,
                          stop_evidence if status==ActionStatus.CANCELED or proven_failure else None,encoded)
                          if status in TERMINAL_STATUSES else None)
                committed_details=material[3] if material is not None else encoded
                seq = self._event(conn, command_id, status, reason_code, committed_details)
                # The snapshot shares this transaction with the terminal status and
                # its event: one authoritative event_seq, no back-fill, and no way
                # to observe a terminal row without its captured facts.
                if material is not None:
                    self._insert_snapshot(conn,command_id,status,seq,material)
                conn.execute("UPDATE commands SET status=?,reason_code=?,details_json=?,event_seq=? WHERE command_id=?",
                             (status, reason_code, committed_details, seq, command_id))
                # Unproved failure/timeout/unknown still retain reservations.
                if status in (ActionStatus.REJECTED, ActionStatus.SUCCEEDED, ActionStatus.CANCELED) or proven_failure:
                    conn.execute("DELETE FROM resources WHERE command_id=?", (command_id,))
                    conn.execute("UPDATE commands SET settled=1 WHERE command_id=?", (command_id,))
                snapshot = self._snapshot(conn, command_id)
                if self._start_session:
                    prune_commands(conn, HISTORY_LIMIT, self._segment_path is not None)
                conn.commit()
                return snapshot
            except BaseException:
                conn.rollback()
                raise
        return self._submit_command_change(work)

    @staticmethod
    def _validate_stop(command_id: str, evidence: StopEvidence | None) -> None:
        if (not isinstance(evidence, StopEvidence) or not ActionLedger._valid_id(command_id)
                or evidence.command_id != command_id or evidence.stopped is not True
                or any(not ActionLedger._valid_id(value)
                       for value in (evidence.source, evidence.reference))):
            raise ValueError("positive structured stop evidence required")
        validate_stop_evidence({"stop_evidence": evidence.to_dict()})

    def reconcile_stop(self, command_id: str, binding: OwnerBinding,
                       evidence: StopEvidence) -> Future[ActionSnapshot]:
        """Release uncertain reservations, without changing immutable terminal state."""
        self._validate_binding(binding)
        self._validate_stop(command_id, evidence)

        def work(conn: sqlite3.Connection) -> ActionSnapshot:
            conn.execute("BEGIN IMMEDIATE")
            try:
                current = self._snapshot(conn, command_id)
                if current is None:
                    raise KeyError(command_id)
                self._binding(current, binding)
                if current.status not in (ActionStatus.UNKNOWN, ActionStatus.TIMED_OUT, ActionStatus.FAILED):
                    raise ValueError("reconciliation requires an uncertain terminal status")
                proof = conn.execute("SELECT source,reference,scope_json FROM stop_evidence WHERE command_id=?", (command_id,)).fetchone()
                if proof is None:
                    conn.execute("INSERT INTO stop_evidence(command_id,source,reference,scope_json) VALUES (?,?,?,?)",
                                 (command_id, evidence.source, evidence.reference, evidence._scope_json))
                elif proof != (evidence.source, evidence.reference, evidence._scope_json):
                    raise ValueError("conflicting stop evidence")
                if current.held_resources:
                    conn.execute("DELETE FROM resources WHERE command_id=?", (command_id,))
                conn.execute("UPDATE commands SET settled=1 WHERE command_id=?", (command_id,))
                snapshot = self._snapshot(conn, command_id)
                if self._start_session:
                    prune_commands(conn, HISTORY_LIMIT, self._segment_path is not None)
                conn.commit()
                return snapshot
            except BaseException:
                conn.rollback()
                raise
        return self._submit_command_change(work)

    def stop_proof(self, command_id: str, binding: OwnerBinding) -> Future[StopEvidence | None]:
        """Query committed positive proof, including commands without resources."""
        self._validate_binding(binding)
        if not self._valid_id(command_id):
            raise ValueError("invalid command_id")
        def work(conn: sqlite3.Connection) -> StopEvidence | None:
            current = self._snapshot(conn, command_id)
            if current is None:
                raise KeyError(command_id)
            self._binding(current, binding)
            row = conn.execute("SELECT source,reference,scope_json FROM stop_evidence WHERE command_id=?",
                               (command_id,)).fetchone()
            if row is None:
                return None
            source, reference, scope_json = row
            proof = StopEvidence(command_id, True, source, reference,
                                 None if scope_json is None else json.loads(scope_json))
            self._validate_stop(command_id, proof)
            return proof
        return self._submit(work)

    def trusted_task_id(self, command_id: str) -> Future[str | None]:
        """Framework identity saved at admission, never taken from plugin params."""
        if not self._valid_id(command_id):
            raise ValueError("invalid command_id")
        def work(conn):
            row = conn.execute("SELECT task_id FROM commands WHERE command_id=?",
                               (command_id,)).fetchone()
            return None if row is None else row[0]
        return self._submit(work)

    def get(self, command_id: str) -> Future[ActionSnapshot | None]:
        if not self._valid_id(command_id):
            raise ValueError("invalid command_id")
        return self._submit(lambda conn: self._snapshot(conn, command_id))

    def step_facts(self, task_id: str, goal_id: str):
        """Read the command, its current event and held resources on the ledger thread."""
        def work(conn):
            rows = conn.execute(
                "SELECT c.command_id,c.latest_event_id,c.status,c.reason_code,c.details_json,c.latest_recorded_ns,c.latest_clock_epoch,s.source,s.reference "
                "FROM commands c LEFT JOIN stop_evidence s ON s.command_id=c.command_id "
                "WHERE c.task_id=? AND json_extract(c.canonical,'$.command.goal_id')=? ORDER BY c.event_seq",
                (task_id, goal_id))
            return [dict(command_id=cid, event_id=eid, status=status, reason=reason, details=json.loads(details),
                         recorded_ns=stamp if epoch == CLOCK_EPOCH else None,
                         held_resources=list(self._snapshot(conn, cid).held_resources),
                         stop_evidence=dict(source=source,reference=ref,stopped=True) if source else None)
                    for cid,eid,status,reason,details,stamp,epoch,source,ref in rows]
        return self._submit(work)

    def execution_snapshot(self, *, current_only: bool = False) -> Future[tuple[tuple[ActionSnapshot, ...], frozenset[str]]]:
        """Ordered authority read of commands, reservations and validated stop proof.

        One writer operation and read transaction fence all earlier commits. This
        deliberately does not use the progress cache or queue a read per command.
        """
        def work(conn):
            conn.execute("BEGIN")
            try:
                rows = self._command_page(conn, "", 10000, current_only=current_only)
                if len(rows) >= 10000:
                    raise RuntimeError("ledger_scan_capacity: B02 needs terminal retention/tombstones")
                uncertain = {row.command_id: row for row in rows if row.status in
                             (ActionStatus.UNKNOWN, ActionStatus.TIMED_OUT, ActionStatus.FAILED)}
                proven = set() if current_only else set(cid for (cid,) in conn.execute(
                    "SELECT command_id FROM commands WHERE settled=1 AND status IN ('unknown','timed_out','failed')"))
                for cid, source, reference, scope in conn.execute(
                        "SELECT s.command_id,s.source,s.reference,s.scope_json FROM stop_evidence s "
                        "JOIN commands c ON c.command_id=s.command_id "
                        "WHERE c.settled=0 AND c.status IN ('unknown','timed_out','failed')"):
                    proof = StopEvidence(cid, True, source, reference,
                                         None if scope is None else json.loads(scope))
                    self._validate_stop(cid, proof)
                    if not uncertain[cid].held_resources:
                        proven.add(cid)
                conn.commit()
                return rows, frozenset(proven)
            except BaseException:
                conn.rollback()
                raise
        return self._submit(work)

    def list_commands(self, *, after_id: str = "", limit: int = 100, current_only: bool = False) -> Future[tuple[ActionSnapshot, ...]]:
        self._page(limit)
        return self._submit(lambda conn: self._command_page(conn, after_id, limit, current_only=current_only))

    @staticmethod
    def _command_page(conn: sqlite3.Connection, after_id: str, limit: int, *, current_only: bool = False) -> tuple[ActionSnapshot, ...]:
        # Limit the commands first so a command owning several resources still
        # occupies one pagination slot. One statement takes a consistent snapshot.
        restriction = "AND settled=0" if current_only else ""
        rows = conn.execute(f"""
            SELECT page.*, r.name
              FROM (SELECT command_id, canonical, status, owner, generation,
                           reason_code, details_json, event_seq
                      FROM commands WHERE command_id > ? {restriction}
                     ORDER BY command_id LIMIT ?) AS page
              LEFT JOIN resources AS r ON r.command_id = page.command_id
             ORDER BY page.command_id, r.name
        """, (after_id, limit))
        page = []
        for _, group in groupby(rows, itemgetter(0)):
            first = next(group)
            held = () if first[-1] is None else (first[-1], *(row[-1] for row in group))
            page.append(ActionSnapshot(*first[:-1], held))
        return tuple(page)

    def _refresh_progress(self, conn: sqlite3.Connection) -> None:
        # The writer publishes only after recovery or a committed command change,
        # before resolving its future. Keep ordered scans for larger histories.
        if conn.in_transaction:
            raise sqlite3.DatabaseError("cannot publish uncommitted action progress")
        view = None
        if conn.execute("SELECT 1 FROM commands LIMIT 1 OFFSET ?", (_PROGRESS_LIMIT,)).fetchone() is None:
            rows = self._command_page(conn, "", _PROGRESS_LIMIT)
            proven = {cid for (cid,) in conn.execute(
                "SELECT command_id FROM commands WHERE settled=1 AND status IN ('unknown','timed_out','failed')")}
            view = (rows, frozenset(proven))
        with self._guard:
            self._committed_progress = view

    def committed_progress(self) -> CommittedProgress | None:
        """Last complete committed view for progress polling, never an authority check."""
        if not self._publish_progress:
            return None
        with self._guard:
            if self._fault is not None:
                raise LedgerFault(str(self._fault)) from self._fault
            if self._closed:
                raise LedgerClosed("ledger is closed")
            if self._admission_blocked:
                raise LedgerBusy("ledger admission is blocked")
            return self._committed_progress

    def terminal_snapshot(self, command_id: str) -> Future[TerminalSnapshot | None]:
        """Committed snapshot for one command, or ``None`` when none was recorded."""
        if not self._valid_id(command_id):
            raise ValueError("invalid command_id")
        columns = ",".join(SNAPSHOT_COLUMNS)
        def work(conn: sqlite3.Connection) -> TerminalSnapshot | None:
            row = conn.execute(f"SELECT {columns} FROM terminal_snapshots WHERE command_id=?",
                               (command_id,)).fetchone()
            return None if row is None else decode_snapshot_row(row)
        return self._submit(work)

    def terminal_snapshot_by_id(self, snapshot_id: str) -> Future[TerminalSnapshot | None]:
        """Look a snapshot up by its stable id; used by the recovery snapshot reader."""
        if not self._valid_id(snapshot_id):
            raise ValueError("invalid snapshot_id")
        columns = ",".join(SNAPSHOT_COLUMNS)
        def work(conn: sqlite3.Connection) -> TerminalSnapshot | None:
            row = conn.execute(f"SELECT {columns} FROM terminal_snapshots WHERE snapshot_id=?",
                               (snapshot_id,)).fetchone()
            return None if row is None else decode_snapshot_row(row)
        return self._submit(work)

    def events(self, *, after_seq: int = 0, limit: int = 100,
               unacknowledged_only: bool = False) -> Future[tuple[LedgerEvent, ...]]:
        self._page(limit)
        if type(after_seq) is not int or not 0 <= after_seq <= MAX_SEQUENCE:
            raise ValueError("invalid event cursor")
        if type(unacknowledged_only) is not bool:
            raise ValueError("unacknowledged_only must be a boolean")
        def work(conn: sqlite3.Connection) -> tuple[LedgerEvent, ...]:
            rows = conn.execute("SELECT e.event_seq,e.command_id,e.status,e.reason_code,e.details_json,e.acknowledged,"
                                "e.event_id,c.ex_session,c.task_id,c.goal_id,c.goal_revision,c.owner "
                                "FROM (SELECT event_seq,command_id,status,reason_code,details_json,acknowledged,event_id "
                                "FROM events WHERE event_seq>? AND (?=0 OR acknowledged=0) "
                                "ORDER BY event_seq LIMIT ?) AS e JOIN "
                                "(SELECT command_id,task_id,owner,"
                                "json_extract(canonical,'$.command.ex_session') AS ex_session,"
                                "json_extract(canonical,'$.command.goal_id') AS goal_id,"
                                "json_extract(canonical,'$.command.goal_revision') AS goal_revision "
                                "FROM commands) AS c ON c.command_id=e.command_id ORDER BY e.event_seq",
                                (after_seq, int(unacknowledged_only), limit)).fetchall()
            return tuple(LedgerEvent(*row) for row in rows)
        return self._submit(work)

    def ack(self, event_seq: int) -> Future[bool]:
        if type(event_seq) is not int or not 0 < event_seq <= MAX_SEQUENCE:
            raise ValueError("invalid event sequence")
        def work(conn: sqlite3.Connection) -> bool:
            conn.execute("BEGIN IMMEDIATE")
            try:
                updated = conn.execute("UPDATE events SET acknowledged=1 WHERE event_seq=?", (event_seq,)).rowcount
                conn.commit()
                return bool(updated)
            except BaseException:
                conn.rollback()
                raise
        return self._submit(work)

    @staticmethod
    def _page(limit: int) -> None:
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("page limit must be between 1 and 500")

    def close(self, *, timeout: float = 10) -> None:
        if (type(timeout) not in (int, float) or not math.isfinite(timeout)
                or timeout <= 0):
            raise ValueError("timeout must be finite and positive")
        with self._guard:
            self._admission_blocked = True
            if not self._closed:
                try:
                    self._queue.put_nowait(None)
                except queue.Full as exc:
                    raise LedgerBusy("writer queue full; close not yet accepted") from exc
                self._closed = True
        self._thread.join(timeout)
        if self._thread.is_alive():
            raise LedgerFault("writer did not shut down within timeout")
        if self._fault is not None:
            raise LedgerFault(str(self._fault)) from self._fault

    def __enter__(self) -> ActionLedger:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
