"""Durable B03 intent journal. No ROS, dispatcher callbacks or motion replay.

All SQL runs on one bounded writer. Future completion means COMMIT completed;
waiting for that Future is the framework caller's responsibility, outside runtime
locks. Public review/void are audit only. Trusted dispositions use a private CAS.
"""
from __future__ import annotations

import hashlib
import json
import math
import queue
import sqlite3
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Callable

from ..environments.command_contract import (
    SCHEMA_VERSION, SegmentIntentDecision, SegmentIntentRecord, derive_goal_id,
)


class SegmentStoreFault(RuntimeError): pass
class SegmentConflict(ValueError): pass


@dataclass(frozen=True, slots=True)
class SegmentReview:
    audit_seq: int
    parent_command_id: str
    segment_id: str
    goal_id: str
    verdict: str
    basis: str
    operator: str
    source: str
    revision: int
    recorded_monotonic_ns: int


@dataclass(frozen=True, slots=True)
class StoredSegment:
    record: SegmentIntentRecord
    review_state: str = 'pending'
    outcome: str = ''
    outcome_reason: str = ''
    attempt_seq: int = 0
    last_attempt: str = ''
    voided: bool = False
    void_reason: str = ''
    recovery_disposition: str = ''
    disposition_evidence_kind: str = ''
    disposition_evidence_ref: str = ''
    revision: int = 0
    updated_monotonic_ns: int = 0
    last_review: SegmentReview | None = None


@dataclass(frozen=True, slots=True)
class SegmentCursor:
    parent_command_id: str
    segment_id: str
    insert_seq: int
    query_kind: str
    parent_scope: str | None


@dataclass(frozen=True, slots=True)
class SegmentPage:
    items: tuple[StoredSegment, ...]
    next_cursor: SegmentCursor | None
    scan_insert_seq: int
    scanned: int


@dataclass(frozen=True, slots=True)
class SegmentStoreHealth:
    blocked: bool = False
    faulted: bool = False
    closed: bool = False
    pending_review: int = 0


TERMINAL_OUTCOMES = frozenset(('succeeded', 'aborted', 'canceled', 'rejected'))


def _text(value, name):
    if not isinstance(value, str) or not value or len(value) > 65536:
        raise ValueError(f'invalid {name}')
    return value


def _integer(value, name):
    if type(value) is not int or value < 0:
        raise ValueError(f'invalid {name}')
    return value


def _record(value):
    if not isinstance(value, SegmentIntentRecord):
        raise ValueError('SegmentIntentRecord required')
    value = SegmentIntentRecord.from_dict(value.to_dict())
    for name in ('parent_command_id','segment_id','goal_id','owner_id','port_id',
                 'endpoint_topic','interface_type','task_id','deadline_session_id','goal_payload_type'):
        _text(getattr(value, name), name)
    for name in ('owner_generation','environment_generation','binding_generation',
                 'deadline_monotonic_ns','recorded_monotonic_ns'):
        _integer(getattr(value, name), name)
    if value.goal_id != derive_goal_id(value.parent_command_id, value.segment_id):
        raise ValueError('goal UUID does not match original parent/segment')
    if hashlib.sha256(value.canonical_payload_json.encode('utf-8')).hexdigest() != value.payload_hash:
        raise ValueError('canonical payload digest mismatch')
    json.loads(value.canonical_payload_json, parse_constant=lambda x: (_ for _ in ()).throw(ValueError(x)))
    return value


def _identity(value):
    data = value.to_dict()
    data.pop('recorded_monotonic_ns')
    return data


def _encode(value):
    return json.dumps(asdict(value), ensure_ascii=False, sort_keys=True,
                      separators=(',', ':'), allow_nan=False)


def _decode(raw):
    data = json.loads(raw)
    data['record'] = _record(SegmentIntentRecord.from_dict(data['record']))
    if data['last_review'] is not None:
        data['last_review'] = SegmentReview(**data['last_review'])
    saved = StoredSegment(**data)
    resolved = saved.outcome in TERMINAL_OUTCOMES or saved.recovery_disposition == 'confirmed_not_sent'
    if saved.review_state != ('resolved' if resolved else 'pending'):
        raise ValueError('inconsistent segment protocol state')
    for name in ('revision','attempt_seq','updated_monotonic_ns'):
        _integer(getattr(saved,name),name)
    if type(saved.voided) is not bool:
        raise ValueError('invalid void flag')
    return saved


def _failed(exc):
    future = Future()
    future.set_exception(exc)
    return future


class SQLiteSegmentStore:
    """Independent intent database; framework-owned, never installed in plugin API."""
    def __init__(self, path: str | Path, *, queue_size: int = 128):
        if type(queue_size) is not int or queue_size < 1:
            raise ValueError('positive queue_size required')
        self.path = Path(path)
        self._guard = threading.Lock()
        self._queue = queue.Queue(queue_size)
        self._health = SegmentStoreHealth()
        self._stop_enqueued = False
        self._disposition_token = object()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Inspect old/corrupt files read-only BEFORE any journal/schema mutation.
        if self.path.exists() and self.path.stat().st_size:
            try:
                conn = sqlite3.connect(self.path.resolve().as_uri()+'?mode=ro', uri=True)
                try:
                    if conn.execute('PRAGMA integrity_check').fetchone() != ('ok',):
                        raise ValueError('integrity check failed')
                    if conn.execute('SELECT version FROM metadata').fetchall() != [(SCHEMA_VERSION,)]:
                        raise ValueError('unsupported segment schema')
                    conn.execute('SELECT audit_seq,parent_id,segment_id,base_revision,material,review FROM reviews LIMIT 1')
                finally:
                    conn.close()
            except Exception as exc:
                raise SegmentStoreFault(f'preserved unsupported/corrupt journal {self.path}: {exc}') from exc
        ready = Future()
        self._worker = threading.Thread(target=self._run, args=(ready,), name='b03-segment-writer', daemon=True)
        self._worker.start()
        ready.result(10)

    @property
    def health(self):
        with self._guard:
            return self._health

    def _run(self, ready):
        conn = None
        try:
            conn = sqlite3.connect(self.path, timeout=0.25, isolation_level=None)
            conn.execute('PRAGMA journal_mode=WAL')
            conn.execute('PRAGMA synchronous=FULL')
            conn.executescript('''
                CREATE TABLE IF NOT EXISTS metadata(version TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS segments(
                    insert_seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    parent_id TEXT NOT NULL, segment_id TEXT NOT NULL,
                    goal_id TEXT NOT NULL UNIQUE, state TEXT NOT NULL,
                    UNIQUE(parent_id,segment_id));
                CREATE TABLE IF NOT EXISTS reviews(
                    audit_seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    parent_id TEXT NOT NULL, segment_id TEXT NOT NULL,
                    base_revision INTEGER NOT NULL, material TEXT NOT NULL, review TEXT NOT NULL,
                    UNIQUE(parent_id,segment_id,base_revision));
            ''')
            if not conn.execute('SELECT 1 FROM metadata').fetchone():
                conn.execute('INSERT INTO metadata VALUES (?)',(SCHEMA_VERSION,))
            conn.execute("BEGIN IMMEDIATE")
            try:
                columns = {r[1] for r in conn.execute("PRAGMA table_info(segments)")}
                if "settled" not in columns:
                    conn.execute("ALTER TABLE segments ADD COLUMN settled INTEGER NOT NULL DEFAULT 0")
                    # One migration from the old journal. A contradictory result always stays current.
                    conn.execute("""UPDATE segments SET settled=1 WHERE
                        (json_extract(state,'$.outcome') IN ('succeeded','aborted','canceled','rejected')
                         OR json_extract(state,'$.recovery_disposition') IN
                         ('confirmed_terminal','confirmed_not_sent','confirmed_stopped_without_result'))
                        AND NOT EXISTS (SELECT 1 FROM reviews r WHERE r.parent_id=segments.parent_id
                          AND r.segment_id=segments.segment_id AND json_extract(r.review,'$.verdict')='conflicting_outcome')""")
                conn.execute("CREATE INDEX IF NOT EXISTS segments_work ON segments(settled,parent_id,segment_id)")
                for parent, segment, goal, raw in conn.execute(
                        "SELECT parent_id,segment_id,goal_id,state FROM segments WHERE settled=0"):
                    record = _decode(raw).record
                    if (parent,segment,goal) != (record.parent_command_id,record.segment_id,record.goal_id):
                        raise ValueError("segment index identity mismatch")
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            historical = conn.execute('SELECT 1 FROM segments WHERE settled=0 LIMIT 1').fetchone()
            if historical:
                # A diagnostic pending count is never permission to open motion.
                # Group 2 must perform framework recovery before clearing this barrier.
                with self._guard: self._health=replace(self._health,blocked=True)
            self._refresh(conn)
            ready.set_result(None)
            while True:
                item = self._queue.get()
                if item is None: break
                work, future = item
                if not future.set_running_or_notify_cancel(): continue
                if self.health.faulted:
                    future.set_exception(SegmentStoreFault('writer fault is latched'))
                    continue
                try:
                    conn.execute('BEGIN IMMEDIATE')
                    result = work(conn)
                    conn.commit()
                    self._refresh(conn)
                except (sqlite3.Error, SegmentStoreFault) as exc:
                    conn.rollback()
                    with self._guard: self._health=replace(self._health,blocked=True,faulted=True)
                    future.set_exception(SegmentStoreFault(str(exc)))
                except Exception as exc:
                    conn.rollback()
                    future.set_exception(exc)
                else:
                    if isinstance(result, SegmentConflict):
                        # The contradictory fact was audited and committed. Report the
                        # refusal only after commit, rather than rolling its evidence back.
                        future.set_exception(result)
                    else:
                        future.set_result(result)
        except BaseException as exc:
            with self._guard: self._health=replace(self._health,blocked=True,faulted=True)
            if not ready.done(): ready.set_exception(SegmentStoreFault(str(exc)))
        finally:
            if conn is not None: conn.close()
            with self._guard: self._health=replace(self._health,closed=True)
            while True:
                try: item=self._queue.get_nowait()
                except queue.Empty: break
                if item is not None and not item[1].done():
                    item[1].set_exception(SegmentStoreFault('writer closed'))

    def _refresh(self, conn):
        pending=conn.execute("SELECT count(*) FROM segments WHERE json_extract(state,'$.review_state')='pending'").fetchone()[0]
        with self._guard: self._health=replace(self._health,pending_review=pending)

    def _submit(self, work, *, write=False):
        future=Future()
        with self._guard:
            h=self._health
            if h.closed or h.faulted or (write and h.blocked):
                return _failed(SegmentStoreFault('journal closed, faulted or blocked'))
            try: self._queue.put_nowait((work,future))
            except queue.Full:
                self._health=replace(h,blocked=True)
                return _failed(SegmentStoreFault('bounded journal queue full'))
        return future

    @staticmethod
    def _get(conn, parent, segment):
        row=conn.execute('SELECT state FROM segments WHERE parent_id=? AND segment_id=?',(parent,segment)).fetchone()
        if row is None: return None
        try: return _decode(row[0])
        except (ValueError,TypeError,KeyError) as exc:
            raise SegmentStoreFault(f'corrupt stored segment {parent}/{segment}: {exc}') from exc

    @staticmethod
    def _put(conn, saved):
        conn.execute('UPDATE segments SET state=? WHERE parent_id=? AND segment_id=?',
                     (_encode(saved),saved.record.parent_command_id,saved.record.segment_id))

    def record_intent(self, record):
        try: record=_record(record)
        except Exception as exc: return _failed(exc)
        def work(conn):
            old=self._get(conn,record.parent_command_id,record.segment_id)
            if old is not None:
                outcome='existing' if _identity(old.record)==_identity(record) else 'conflict'
                return SegmentIntentDecision(outcome,old.record)
            other=conn.execute('SELECT 1 FROM segments WHERE goal_id=?',(record.goal_id,)).fetchone()
            if other: raise SegmentConflict('UUID already owned')
            saved=StoredSegment(record,updated_monotonic_ns=record.recorded_monotonic_ns)
            conn.execute('INSERT INTO segments(parent_id,segment_id,goal_id,state) VALUES (?,?,?,?)',
                         (record.parent_command_id,record.segment_id,record.goal_id,_encode(saved)))
            return SegmentIntentDecision('created',record)
        return self._submit(work,write=True)

    def get_segment(self, *, parent_command_id, segment_id):
        _text(parent_command_id,'parent'); _text(segment_id,'segment')
        return self._submit(lambda conn:self._get(conn,parent_command_id,segment_id))

    def _page(self, kind, parent, limit, cursor):
        if type(limit) is not int or not 1 <= limit <= 1000: raise ValueError('invalid page limit')
        if cursor is not None:
            if (not isinstance(cursor,SegmentCursor) or cursor.query_kind!=kind or cursor.parent_scope!=parent
                    or type(cursor.insert_seq) is not int or cursor.insert_seq < 0):
                return _failed(ValueError('cursor scope mismatch'))
        def work(conn):
            upper=cursor.insert_seq if cursor else conn.execute('SELECT coalesce(max(insert_seq),0) FROM segments').fetchone()[0]
            after=(cursor.parent_command_id,cursor.segment_id) if cursor else ('','')
            sql='SELECT parent_id,segment_id,state FROM segments WHERE insert_seq<=? AND (parent_id,segment_id)>(?,?)'
            args=[upper,*after]
            if parent is not None: sql+=' AND parent_id=?'; args.append(parent)
            if kind=='current': sql+=" AND settled=0"
            if kind=='pending': sql+=" AND json_extract(state,'$.review_state')='pending'"
            sql+=' ORDER BY parent_id,segment_id LIMIT ?'; args.append(limit+1)
            rows=conn.execute(sql,args).fetchall()
            chosen=rows[:limit]
            next_cursor=(SegmentCursor(chosen[-1][0],chosen[-1][1],upper,kind,parent)
                         if len(rows)>limit else None)
            return SegmentPage(tuple(_decode(row[2]) for row in chosen),next_cursor,upper,len(chosen))
        return self._submit(work)

    def list_all(self, *, limit=100, cursor=None): return self._page('all',None,limit,cursor)
    def list_current(self, *, limit=100, cursor=None): return self._page('current',None,limit,cursor)
    def list_pending(self, *, limit=100, cursor=None): return self._page('pending',None,limit,cursor)
    def list_for_parent(self, *, parent_command_id, limit=100, cursor=None):
        _text(parent_command_id,'parent')
        return self._page('parent',parent_command_id,limit,cursor)

    def _change(self, parent, segment, revision, at, change):
        _integer(revision,'revision'); _integer(at,'timestamp')
        def work(conn):
            old=self._get(conn,parent,segment)
            if old is None: raise KeyError((parent,segment))
            if old.revision!=revision: raise SegmentConflict('revision changed')
            new=replace(change(old),revision=revision+1,updated_monotonic_ns=at)
            self._put(conn,new)
            return new
        return self._submit(work)

    def record_outcome(self, *, parent_command_id, segment_id, outcome, reason,
                       expected_revision, at_monotonic_ns):
        _text(outcome,'outcome')
        _integer(expected_revision,'revision'); _integer(at_monotonic_ns,'timestamp')
        if not isinstance(reason,str): raise ValueError('reason must be text')
        def work(conn):
            old=self._get(conn,parent_command_id,segment_id)
            if old is None: raise KeyError(segment_id)
            if old.revision!=expected_revision: raise SegmentConflict('revision changed')
            if old.outcome in TERMINAL_OUTCOMES and old.outcome!=outcome:
                basis=json.dumps(dict(existing=old.outcome,received=outcome,reason=reason),sort_keys=True)
                seq=conn.execute('INSERT INTO reviews(parent_id,segment_id,base_revision,material,review) VALUES (?,?,?,?,?)',
                                 (parent_command_id,segment_id,expected_revision,basis,'{}')).lastrowid
                review=SegmentReview(seq,parent_command_id,segment_id,old.record.goal_id,
                                     'conflicting_outcome',basis,'framework','protocol',expected_revision+1,at_monotonic_ns)
                conn.execute('UPDATE reviews SET review=? WHERE audit_seq=?',(_encode(review),seq))
                self._put(conn,replace(old,last_review=review,revision=expected_revision+1,
                                       updated_monotonic_ns=at_monotonic_ns))
                conn.execute("UPDATE segments SET settled=0 WHERE parent_id=? AND segment_id=?",
                             (parent_command_id,segment_id))
                with self._guard: self._health=replace(self._health,blocked=True)
                return SegmentConflict('contradictory terminal result saved; review required')
            new=replace(old,outcome=outcome,outcome_reason=reason,
                        review_state='resolved' if outcome in TERMINAL_OUTCOMES else 'pending',
                        revision=expected_revision+1,updated_monotonic_ns=at_monotonic_ns)
            self._put(conn,new)
            if outcome in TERMINAL_OUTCOMES:
                self._settle(conn, parent_command_id, segment_id)
            return new
        return self._submit(work)

    @staticmethod
    def _settle(conn, parent, segment):
        conn.execute("""UPDATE segments SET settled=1 WHERE parent_id=? AND segment_id=? AND NOT EXISTS
            (SELECT 1 FROM reviews WHERE parent_id=? AND segment_id=? AND
             json_extract(review,'$.verdict')='conflicting_outcome')""", (parent,segment,parent,segment))

    def record_attempt(self, *, parent_command_id, segment_id, kind, expected_revision, at_monotonic_ns):
        if kind not in ('send','cancel'): raise ValueError('invalid attempt kind')
        return self._change(parent_command_id,segment_id,expected_revision,at_monotonic_ns,
                            lambda old:replace(old,attempt_seq=old.attempt_seq+1,last_attempt=kind))

    def record_void(self, *, parent_command_id, segment_id, reason, expected_revision, at_monotonic_ns):
        _text(reason,'reason')
        return self._change(parent_command_id,segment_id,expected_revision,at_monotonic_ns,
                            lambda old:replace(old,voided=True,void_reason=reason,
                                               recovery_disposition=(old.recovery_disposition or 'voided_by_operator')))

    def record_review(self, *, parent_command_id, segment_id, goal_id, verdict, basis,
                      operator, source, expected_revision, at_monotonic_ns):
        for name,value in [('goal',goal_id),('verdict',verdict),('basis',basis),('operator',operator),('source',source)]: _text(value,name)
        _integer(expected_revision,'revision'); _integer(at_monotonic_ns,'timestamp')
        material=json.dumps([goal_id,verdict,basis,operator,source],separators=(',',':'))
        def work(conn):
            duplicate=conn.execute('SELECT material,review FROM reviews WHERE parent_id=? AND segment_id=? AND base_revision=?',
                                   (parent_command_id,segment_id,expected_revision)).fetchone()
            if duplicate:
                if duplicate[0]!=material: raise SegmentConflict('conflicting review')
                return SegmentReview(**json.loads(duplicate[1]))
            old=self._get(conn,parent_command_id,segment_id)
            if old is None: raise KeyError(segment_id)
            if old.record.goal_id!=goal_id or old.revision!=expected_revision:
                raise SegmentConflict('review identity/revision mismatch')
            seq=conn.execute('INSERT INTO reviews(parent_id,segment_id,base_revision,material,review) VALUES (?,?,?,?,?)',
                             (parent_command_id,segment_id,expected_revision,material,'{}')).lastrowid
            review=SegmentReview(seq,parent_command_id,segment_id,goal_id,verdict,basis,operator,source,
                                 expected_revision+1,at_monotonic_ns)
            conn.execute('UPDATE reviews SET review=? WHERE audit_seq=?',(_encode(review),seq))
            self._put(conn,replace(old,last_review=review,revision=review.revision,updated_monotonic_ns=at_monotonic_ns))
            return review
        return self._submit(work)

    def _record_disposition(self, *, token, segment, disposition, evidence_kind, evidence_ref,
                            operator, expected_revision):
        if token is not self._disposition_token: return _failed(PermissionError('framework only'))
        # This is called only after framework evidence resolution, outside runtime locks.
        # Private SQL task combines the disposition and its audit in one transaction.
        def work(conn):
            record=segment.record
            old=self._get(conn,record.parent_command_id,record.segment_id)
            if old is None or old.record!=record or old.revision!=expected_revision:
                raise SegmentConflict('disposition identity/revision changed')
            at=time.monotonic_ns()
            material=json.dumps([record.goal_id,disposition,evidence_kind,evidence_ref,operator],separators=(',',':'))
            seq=conn.execute('INSERT INTO reviews(parent_id,segment_id,base_revision,material,review) VALUES (?,?,?,?,?)',
                             (record.parent_command_id,record.segment_id,expected_revision,material,'{}')).lastrowid
            review=SegmentReview(seq,record.parent_command_id,record.segment_id,record.goal_id,
                                 disposition,evidence_ref,operator,'framework:'+evidence_kind,expected_revision+1,at)
            conn.execute('UPDATE reviews SET review=? WHERE audit_seq=?',(_encode(review),seq))
            new=replace(old,recovery_disposition=disposition,disposition_evidence_kind=evidence_kind,
                        disposition_evidence_ref=evidence_ref,last_review=review,revision=expected_revision+1,
                        updated_monotonic_ns=at)
            if disposition == 'confirmed_not_sent':
                if old.revision or old.outcome or old.attempt_seq or old.voided or old.recovery_disposition:
                    raise SegmentConflict('pre-queue receipt requires an untouched original intent')
                new = replace(new, review_state='resolved')
            if disposition == 'voided_by_operator':
                new=replace(new,voided=True,void_reason=evidence_ref,
                            recovery_disposition=(old.recovery_disposition or disposition),
                            disposition_evidence_kind=old.disposition_evidence_kind,
                            disposition_evidence_ref=old.disposition_evidence_ref)
            self._put(conn,new)
            if disposition in ('confirmed_terminal','confirmed_not_sent','confirmed_stopped_without_result'):
                self._settle(conn, record.parent_command_id, record.segment_id)
            return new
        return self._submit(work)

    def close(self, *, timeout=10.0):
        if isinstance(timeout,bool) or not isinstance(timeout,(int,float)) or not math.isfinite(timeout) or timeout<=0:
            raise ValueError('finite positive close timeout required')
        end=time.monotonic()+timeout
        with self._guard:
            self._health=replace(self._health,closed=True)
            enqueue=not self._stop_enqueued and self._worker.is_alive()
            if enqueue: self._stop_enqueued=True
        if enqueue:
            try: self._queue.put(None,timeout=max(0,end-time.monotonic()))
            except queue.Full:
                with self._guard: self._stop_enqueued=False
                raise TimeoutError('journal drain timed out')
        self._worker.join(max(0,end-time.monotonic()))
        if self._worker.is_alive(): raise TimeoutError('journal writer still running')

    def _begin_recovery(self, token):
        if token is not self._disposition_token: raise PermissionError('framework only')
        with self._guard: self._health=replace(self._health,blocked=True)

    def _finish_recovery(self, *, token, expected_versions):
        if token is not self._disposition_token: return _failed(PermissionError('framework only'))
        expected=tuple(sorted(expected_versions))
        def work(conn):
            actual=tuple((parent,segment,_decode(raw).revision) for parent,segment,raw in
                         conn.execute('SELECT parent_id,segment_id,state FROM segments WHERE settled=0 ORDER BY parent_id,segment_id'))
            if actual!=expected: raise SegmentConflict('journal changed during recovery scan; rescan required')
            with self._guard:
                if self._health.faulted or self._health.closed: raise SegmentStoreFault('unhealthy journal')
                self._health=replace(self._health,blocked=False)
            return True
        return self._submit(work)


    def _record_unsent_creation(self, record, source, reference):
        """Persist an original pre-queue refusal. A duplicate cannot create this receipt."""
        if source not in ('intent_wait_timeout', 'reviewed_pre_queue_refusal'):
            return _failed(ValueError('invalid pre-queue evidence source'))
        return self._record_disposition(
            token=self._disposition_token, segment=StoredSegment(record), disposition='confirmed_not_sent',
            evidence_kind=source, evidence_ref=reference, operator='framework:pre_queue',
            expected_revision=0)

    def _audited_pre_queue_refusal(self, segment):
        def work(conn):
            rec = segment.record
            rows = conn.execute('SELECT material,review FROM reviews WHERE parent_id=? AND segment_id=? ORDER BY audit_seq',
                                (rec.parent_command_id, rec.segment_id)).fetchall()
            if len(rows) != 1 or segment.revision != 1 or segment.attempt_seq or segment.outcome or segment.voided:
                return False
            material, raw = rows[0]
            review = SegmentReview(**json.loads(raw))
            expected = [rec.goal_id, 'confirmed_not_sent', segment.disposition_evidence_kind,
                        segment.disposition_evidence_ref, 'framework:pre_queue']
            return (json.loads(material) == expected and review == segment.last_review
                    and review.goal_id == rec.goal_id and review.revision == 1
                    and review.verdict == expected[1] and review.basis == expected[3]
                    and review.source == 'framework:' + expected[2])
        return self._submit(work)

    def _refuse_late_intent(self, record, future):
        # Runs on the writer thread. Queue the audit without waiting on that thread.
        try:
            decision = future.result()
        except Exception:
            return
        if decision.outcome == 'created' and decision.record == record:
            self._record_unsent_creation(record, 'intent_wait_timeout', record.goal_id)

    def _verified_terminal_audit(self, record, reference):
        def work(conn):
            verified=0
            conflict=0
            for seq,material,raw in conn.execute('SELECT audit_seq,material,review FROM reviews WHERE parent_id=? AND segment_id=? ORDER BY audit_seq',
                                               (record.parent_command_id,record.segment_id)):
                review=SegmentReview(**json.loads(raw))
                if review.goal_id!=record.goal_id: raise SegmentStoreFault('audit goal identity mismatch')
                if review.verdict=='conflicting_outcome': conflict=seq
                if (review.verdict=='confirmed_terminal' and review.source=='framework:control_node_terminal'
                        and review.basis==reference and json.loads(material)==[
                            record.goal_id,'confirmed_terminal','control_node_terminal',reference,review.operator]):
                    verified=seq
            return verified>conflict
        return self._submit(work)


class FrameworkRecoveryDispositionService:
    """Framework-only evidence resolver; never exposed by plugin/wire APIs.

    Parent stop evidence is coarser than a segment. This first version accepts it
    only when its committed reference explicitly names the original UUID and its
    structured stop window is present. Older unscoped proof remains blocked.
    Snapshot stops additionally require a framework durable snapshot reader and the
    same committed parent proof. A snapshot's existence alone grants nothing.
    """
    def __init__(self, store: SQLiteSegmentStore, ledger, *, snapshot_reader=None,
                 timeout=2.0, queue_size=64):
        from .ledger import ActionLedger
        if not isinstance(store,SQLiteSegmentStore) or not isinstance(ledger,ActionLedger):
            raise TypeError('real framework journal and parent ledger required')
        if isinstance(timeout,bool) or not isinstance(timeout,(int,float)) or not math.isfinite(timeout) or timeout<=0:
            raise ValueError('finite bounded evidence timeout required')
        if type(queue_size) is not int or queue_size<1: raise ValueError('invalid queue bound')
        self._store,self._ledger,self._snapshot_reader=store,ledger,snapshot_reader
        self._timeout=timeout
        self._slots=threading.BoundedSemaphore(queue_size)
        self._pool=ThreadPoolExecutor(max_workers=1,thread_name_prefix='b03-evidence')
        self._closed=False
        self._guard=threading.Lock()

    def _submit(self, work):
        with self._guard:
            if self._closed: return _failed(SegmentStoreFault('evidence resolver closed'))
            if not self._slots.acquire(blocking=False): return _failed(SegmentStoreFault('evidence queue full'))
            try: future=self._pool.submit(work)
            except BaseException:
                self._slots.release()
                raise
        future.add_done_callback(lambda _:self._slots.release())
        return future

    def _load(self, segment, revision):
        from .ledger import OwnerBinding
        if not isinstance(segment,StoredSegment): raise ValueError('StoredSegment required')
        _integer(revision,'revision')
        record=segment.record
        current=self._store.get_segment(parent_command_id=record.parent_command_id,
                                         segment_id=record.segment_id).result(self._timeout)
        if current is None or current!=segment or current.revision!=revision:
            raise SegmentConflict('segment changed during evidence resolution')
        parent=self._ledger.get(record.parent_command_id).result(self._timeout)
        task=self._ledger.trusted_task_id(record.parent_command_id).result(self._timeout)
        if (parent is None or parent.owner!=record.owner_id or parent.generation!=record.owner_generation
                or task!=record.task_id):
            raise SegmentConflict('durable parent/owner/task identity mismatch')
        return current,OwnerBinding(record.owner_id,record.owner_generation)

    @staticmethod
    def _snapshot_matches(snapshot,expected):
        if not isinstance(snapshot,dict): return False
        if 'targets' not in snapshot:
            # Compatibility with existing framework readers. The durable EX reader
            # always supplies targets, including an empty list when none were seen.
            return all(snapshot.get(key)==value for key,value in expected.items())
        parent={key:value for key,value in expected.items() if key not in ('segment_id','goal_id')}
        if any(snapshot.get(key)!=value for key,value in parent.items()): return False
        targets=snapshot.get('targets')
        if not isinstance(targets,list): return False
        scope={key:expected[key] for key in ('segment_id','goal_id','owner_id','owner_generation','task_id')}
        return any(isinstance(item,dict) and all(item.get(key)==value for key,value in scope.items()) for item in targets)

    def confirm_terminal(self, *, segment, disposition, evidence_kind, evidence_ref,
                         operator, expected_revision):
        def work():
            _text(operator,'operator'); _text(evidence_ref,'evidence reference')
            current,binding=self._load(segment,expected_revision)
            record=current.record
            if (disposition,evidence_kind)==('confirmed_terminal','control_node_terminal'):
                if current.outcome not in TERMINAL_OUTCOMES or evidence_ref!=f'outcome:{current.revision}':
                    raise ValueError('no matching committed original terminal result')
            elif disposition=='confirmed_stopped_without_result' and evidence_kind in ('ledger_stop_proof','ex_snapshot_stop'):
                proof=self._ledger.stop_proof(record.parent_command_id,binding).result(self._timeout)
                if (proof is None or proof.stopped is not True or proof.reference!=record.goal_id
                        or proof.source!='stop_window' or proof.scope is None):
                    raise ValueError('no committed positive stop window scoped to original UUID')
                if evidence_kind=='ledger_stop_proof':
                    if evidence_ref!=proof.reference: raise ValueError('stop proof reference mismatch')
                else:
                    if self._snapshot_reader is None: raise ValueError('durable EX snapshot reader not wired')
                    snapshot=self._snapshot_reader(evidence_ref).result(self._timeout)
                    expected=dict(snapshot_id=evidence_ref,parent_command_id=record.parent_command_id,
                                  segment_id=record.segment_id,goal_id=record.goal_id,
                                  owner_id=record.owner_id,owner_generation=record.owner_generation,
                                  task_id=record.task_id,stop_evidence_ref=proof.reference)
                    if not self._snapshot_matches(snapshot,expected):
                        raise ValueError('snapshot stop identity/evidence mismatch')
            else:
                raise ValueError('unsupported disposition/evidence combination')
            return self._store._record_disposition(
                token=self._store._disposition_token,segment=current,disposition=disposition,
                evidence_kind=evidence_kind,evidence_ref=evidence_ref,operator=operator,
                expected_revision=expected_revision).result(self._timeout)
        return self._submit(work)

    def void(self, *, segment, reason, operator, expected_revision):
        def work():
            _text(operator,'operator')
            current,_=self._load(segment,expected_revision)
            _text(reason,'reason')
            return self._store._record_disposition(token=self._store._disposition_token,
                         segment=current,disposition='voided_by_operator',evidence_kind='',evidence_ref=reason,
                         operator=operator,expected_revision=expected_revision).result(self._timeout)
        return self._submit(work)


    def _verify_pre_queue(self, current, binding):
        rec = current.record
        parent = self._ledger.get(rec.parent_command_id).result(self._timeout)
        snap = self._ledger.terminal_snapshot(rec.parent_command_id).result(self._timeout)
        if (parent.status != 'unknown' or parent.reason_code != 'segment_store_write_failed'
                or snap is None or snap.status != parent.status or snap.command_id != rec.parent_command_id
                or snap.event_seq != parent.event_seq or snap.target_refs or snap.schema_version < 2):
            raise ValueError('parent does not attest a pre-queue refusal')
        identity = dict(snap.identity)
        expected = dict(parent_command_id=rec.parent_command_id, owner_id=rec.owner_id,
                        owner_generation=str(rec.owner_generation), task_id=rec.task_id, operation='start')
        if any(identity.get(k) != v for k, v in expected.items()):
            raise ValueError('pre-queue parent identity mismatch')
        if current.disposition_evidence_kind == 'intent_wait_timeout':
            if current.disposition_evidence_ref != rec.goal_id:
                raise ValueError('wrong timed-out creation UUID')
        elif current.disposition_evidence_kind == 'reviewed_pre_queue_refusal':
            proof = self._ledger.stop_proof(rec.parent_command_id, binding).result(self._timeout)
            if (proof is None or proof.stopped is not True or proof.source != 'reviewed_pre_queue_refusal'
                    or proof.reference != current.disposition_evidence_ref
                    or not proof.reference.startswith(rec.goal_id + ':sha256:')):
                raise ValueError('missing independently reviewed original-goal evidence')
            digest = proof.reference.split(':')[-1]
            if len(digest) != 64 or any(c not in '0123456789abcdef' for c in digest):
                raise ValueError('invalid original-goal evidence digest')
        else:
            raise ValueError('unknown pre-queue refusal source')
        if not self._store._audited_pre_queue_refusal(current).result(self._timeout):
            raise ValueError('pre-queue framework receipt absent or contradicted')
        return True

    def verify_existing(self, *, segment):
        """Revalidate committed disposition after restart without inventing a new proof."""
        def work():
            current,binding=self._load(segment,segment.revision)
            record=current.record
            if current.recovery_disposition == 'confirmed_not_sent':
                return self._verify_pre_queue(current, binding)
            kind=current.disposition_evidence_kind
            reference=current.disposition_evidence_ref
            if current.recovery_disposition=='confirmed_terminal' and kind=='control_node_terminal':
                if current.outcome not in TERMINAL_OUTCOMES:
                    raise ValueError('terminal result is no longer definite')
                if not self._store._verified_terminal_audit(record,reference).result(self._timeout):
                    raise ValueError('no committed framework verification or later conflicting result')
                return True
            if current.recovery_disposition!='confirmed_stopped_without_result' or kind not in ('ledger_stop_proof','ex_snapshot_stop'):
                raise ValueError('no revalidatable positive disposition')
            proof=self._ledger.stop_proof(record.parent_command_id,binding).result(self._timeout)
            if (proof is None or proof.stopped is not True or proof.reference!=record.goal_id
                    or proof.source!='stop_window' or proof.scope is None):
                raise ValueError('committed original-goal stop proof missing')
            if kind=='ledger_stop_proof':
                if reference!=proof.reference: raise ValueError('proof reference changed')
            else:
                if self._snapshot_reader is None: raise ValueError('snapshot provider unavailable')
                snapshot=self._snapshot_reader(reference).result(self._timeout)
                expected=dict(snapshot_id=reference,parent_command_id=record.parent_command_id,
                              segment_id=record.segment_id,goal_id=record.goal_id,owner_id=record.owner_id,
                              owner_generation=record.owner_generation,task_id=record.task_id,
                              stop_evidence_ref=proof.reference)
                if not self._snapshot_matches(snapshot,expected):
                    raise ValueError('snapshot identity mismatch')
            return True
        return self._submit(work)

    def close(self):
        with self._guard: self._closed=True
        self._pool.shutdown(wait=True,cancel_futures=True)
