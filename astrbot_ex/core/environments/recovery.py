"""Framework-only recovery grants, independent of expired motion authorization.

Issuance reads durable scope on a framework worker, outside runtime locks. Native
execution verifies only registered immutable memory facts on the existing ROS
lane. This capability never authorizes SendGoal or a public arbitrary Service.
"""
from __future__ import annotations
import json
import math
import threading
import time
from dataclasses import dataclass, fields
from ..actions.ledger import ActionLedger
from ..actions.snapshots import SnapshotTargetRef
from ..actions.segments import SQLiteSegmentStore, StoredSegment, FrameworkRecoveryDispositionService, SegmentConflict
from concurrent.futures import ThreadPoolExecutor, wait


@dataclass(frozen=True, slots=True)
class RecoveryTransportView:
    transport_id: str
    session_id: str
    environment_generation: int
    binding_generation: int
    endpoint_topic: str
    interface_type: str
    ready: bool


@dataclass(frozen=True, slots=True)
class RecoveryGrant:
    parent_command_id: str
    segment_id: str
    goal_id: str
    owner_id: str
    owner_generation: int
    task_id: str
    endpoint_topic: str
    interface_type: str
    resources: tuple[str,...]
    transport_id: str
    session_id: str
    environment_generation: int
    binding_generation: int
    allowed_operations: tuple[str,...]
    expires_monotonic_ns: int


def _scope(value): return tuple(getattr(value,item.name) for item in fields(value))


class RecoveryAuthorizationService:
    """Private framework issuer; do not wire it into a plugin or HTTP context."""
    def __init__(self, ledger: ActionLedger, store: SQLiteSegmentStore, *,
                 clock_ns=time.monotonic_ns, timeout=2.0, capacity=4096):
        if not isinstance(ledger,ActionLedger) or not isinstance(store,SQLiteSegmentStore):
            raise TypeError('real framework ledger and segment store required')
        if (isinstance(timeout,bool) or not isinstance(timeout,(int,float))
                or not math.isfinite(timeout) or timeout<=0): raise ValueError('bounded timeout required')
        self._ledger,self._store,self._clock_ns=ledger,store,clock_ns
        self._timeout,self._capacity=timeout,capacity
        self._lock=threading.Lock()
        self._issued={}

    def issue(self, *, segment: StoredSegment, transport, operation: str, ttl_sec=2.0):
        """Called only by framework recovery coordinator, never a ROS callback."""
        if operation not in ('query_result','cancel_goal'): raise ValueError('recovery cannot send motion')
        if (isinstance(ttl_sec,bool) or not isinstance(ttl_sec,(int,float))
                or not math.isfinite(ttl_sec) or not 0<ttl_sec<=10): raise ValueError('invalid grant deadline')
        if not isinstance(segment,StoredSegment): raise ValueError('durable segment required')
        record=segment.record
        original=self._store.get_segment(parent_command_id=record.parent_command_id,
                                          segment_id=record.segment_id).result(self._timeout)
        if original is None or original.record!=record:
            raise ValueError('original immutable segment identity changed')
        parent=self._ledger.get(record.parent_command_id).result(self._timeout)
        task=self._ledger.trusted_task_id(record.parent_command_id).result(self._timeout)
        if (parent is None or parent.owner!=record.owner_id or parent.generation!=record.owner_generation
                or task!=record.task_id): raise ValueError('durable parent/owner/task mismatch')
        canonical=json.loads(parent.canonical_command)
        resources=canonical.get('resources')
        if (not isinstance(resources,list) or not resources
                or any(not isinstance(value,str) or not value for value in resources)):
            raise ValueError('historical resource scope is unknown')
        resources=tuple(sorted(set(resources)))
        view=getattr(transport,'view',None)
        if (not isinstance(view,RecoveryTransportView) or not view.ready
                or view.endpoint_topic!=record.endpoint_topic or view.interface_type!=record.interface_type
                or not view.transport_id or not view.session_id):
            raise ValueError('original endpoint has no current verified recovery transport')
        grant=RecoveryGrant(record.parent_command_id,record.segment_id,record.goal_id,
                            record.owner_id,record.owner_generation,record.task_id,
                            record.endpoint_topic,record.interface_type,resources,
                            view.transport_id,view.session_id,view.environment_generation,view.binding_generation,
                            (operation,),self._clock_ns()+int(ttl_sec*1_000_000_000))
        with self._lock:
            now=self._clock_ns()
            self._issued={key:value for key,value in self._issued.items()
                          if value[1][-1]>now}
            if len(self._issued)>=self._capacity: raise RuntimeError('recovery grant registry full')
            self._issued[id(grant)]=(grant,_scope(grant),transport,view,_scope(view))
        return grant

    def revoke(self, grant):
        with self._lock: self._issued.pop(id(grant),None)

    def execute(self, grant, *, operation, transport, call):
        """Validate cached scope immediately before original-UUID query/cancel."""
        if operation not in ('query_result','cancel_goal'): raise PermissionError('motion is not a recovery operation')
        with self._lock:
            issued=self._issued.get(id(grant))
            if (issued is None or issued[0] is not grant or _scope(grant)!=issued[1]
                    or operation not in grant.allowed_operations or transport is not issued[2]
                    or getattr(transport,'view',None) is not issued[3]
                    or _scope(issued[3])!=issued[4] or not issued[3].ready
                    or self._clock_ns()>=grant.expires_monotonic_ns):
                raise PermissionError('unregistered, changed, expired or rebound recovery grant')
        # Native caller is already on the shared owning lane. No DB/port/D/registry
        # lock is acquired here, and no synchronous Future wait is introduced.
        return call()


@dataclass(frozen=True, slots=True)
class RecoveryStatus:
    complete: bool
    scanned: int
    reason: str = ''


class RecoveryCoordinator:
    """Framework SQL/evidence work plus nonblocking original-goal lane requests."""
    def __init__(self, registry, store, ledger, *, transport_provider, close_motion_gate,
                 clock_ns=time.monotonic_ns, attempt_timeout_sec=2.0, retry_backoff_sec=.25,
                 max_attempts=3, snapshot_reader=None, report_parent_deadline=None):
        if (not callable(transport_provider) or not callable(close_motion_gate)
                or type(max_attempts) is not int or not 1<=max_attempts<=16):
            raise ValueError('bounded framework recovery capabilities required')
        for value in (attempt_timeout_sec,retry_backoff_sec):
            if isinstance(value,bool) or not isinstance(value,(int,float)) or not math.isfinite(value) or value<0:
                raise ValueError('finite recovery timing required')
        if attempt_timeout_sec<=0: raise ValueError('positive attempt timeout required')
        self.registry,self.store,self.ledger=registry,store,ledger
        self.transport_provider,self.close_motion_gate=transport_provider,close_motion_gate
        self.clock_ns=clock_ns
        self.report_parent_deadline=report_parent_deadline
        self._deadline_reports=set()
        self.issuer=RecoveryAuthorizationService(ledger,store,clock_ns=clock_ns)
        self.dispositions=FrameworkRecoveryDispositionService(store,ledger,snapshot_reader=snapshot_reader)
        self.timeout_ns=int(attempt_timeout_sec*1e9)
        self.backoff_ns=int(retry_backoff_sec*1e9)
        self.max_attempts=max_attempts
        self._pool=ThreadPoolExecutor(max_workers=1,thread_name_prefix='b03-recovery')
        self._guard=threading.Lock()
        self._tick_lock=threading.Lock()
        self._requests={}
        self._jobs=set()
        self._scan=None
        self._closed=False
        registry.recovery=self

    def _submit(self, call):
        with self._guard:
            if self._closed: raise RuntimeError('recovery coordinator closed')
            self._jobs={job for job in self._jobs if not job.done()}
            if len(self._jobs)>=64: raise RuntimeError('bounded recovery work queue full')
            future=self._pool.submit(call)
            self._jobs.add(future)
            return future

    def recover_async(self):
        with self._guard:
            if self._scan is not None and not self._scan.done(): return self._scan
        # EX closes motion before any scan. Completion never opens that gate.
        self.close_motion_gate()
        self.registry.begin_recovery()
        self.store._begin_recovery(self.store._disposition_token)
        self._scan=self._submit(self._recover)
        return self._scan

    def _confirm_normal_completion(self, saved: StoredSegment, parent) -> StoredSegment:
        """Recover an ordinary committed success, not a stop or an uncertain send.

        A clean first result has no recovery audit yet. Require independent
        corroboration from the parent's immutable commit before using the
        existing revision-checked terminal confirmation and audit path.
        """
        if (saved.outcome != 'succeeded' or saved.review_state != 'resolved'
                or saved.revision != 1 or saved.attempt_seq or saved.last_attempt
                or saved.voided or saved.last_review is not None
                or saved.recovery_disposition or saved.disposition_evidence_kind
                or saved.disposition_evidence_ref
                or parent.status != 'succeeded' or parent.held_resources):
            return saved
        record = saved.record
        snapshot = self.ledger.terminal_snapshot(record.parent_command_id).result(2)
        if (snapshot is None or snapshot.status != parent.status
                or snapshot.command_id != record.parent_command_id
                or snapshot.event_seq != parent.event_seq
                or snapshot.snapshot_id != parent.details.get('terminal_snapshot_id')
                or snapshot.missing_reason == 'target_reference_mismatch'
                or not record.recorded_monotonic_ns <= saved.updated_monotonic_ns
                    <= snapshot.observed_monotonic_ns <= snapshot.recorded_monotonic_ns):
            return saved
        identity = snapshot.identity_dict
        if (identity.get('parent_command_id') != record.parent_command_id
                or identity.get('owner_id') != record.owner_id
                or identity.get('owner_generation') != str(record.owner_generation)
                or identity.get('task_id') != record.task_id):
            return saved
        expected = SnapshotTargetRef(record.segment_id, record.goal_id, record.owner_id,
                                     record.owner_generation, record.task_id, 'succeeded', False)
        refs = snapshot.target_refs
        if (expected not in refs or any(ref.outcome != 'succeeded' or ref.requires_reconciliation
                                       for ref in refs)):
            return saved
        return self.dispositions.confirm_terminal(
            segment=saved, disposition='confirmed_terminal', evidence_kind='control_node_terminal',
            evidence_ref=f'outcome:{saved.revision}', operator='framework:startup-success',
            expected_revision=saved.revision).result(3)

    def _recover(self):
        scanned=0
        versions=[]
        unresolved=[]
        cursor=None
        try:
            while True:
                if self._closed: return RecoveryStatus(False,scanned,'recovery coordinator is closing')
                page=self.store.list_all(limit=100,cursor=cursor).result(2)
                for saved in page.items:
                    if self._closed: return RecoveryStatus(False,scanned,'recovery coordinator is closing')
                    record=saved.record
                    parent=self.ledger.get(record.parent_command_id).result(2)
                    if self._closed: return RecoveryStatus(False,scanned,'recovery coordinator is closing')
                    task=self.ledger.trusted_task_id(record.parent_command_id).result(2)
                    valid=(parent is not None and parent.owner==record.owner_id
                           and parent.generation==record.owner_generation and task==record.task_id)
                    resources=()
                    if valid:
                        raw=json.loads(parent.canonical_command).get('resources')
                        if isinstance(raw,list) and raw and all(isinstance(name,str) and name for name in raw):
                            resources=tuple(sorted(set(raw)))
                        else: valid=False
                    verified=False
                    if valid:
                        try:
                            saved = self._confirm_normal_completion(saved, parent)
                            verified = self.dispositions.verify_existing(segment=saved).result(3) is True
                        except (ValueError,KeyError): verified=False
                    self.registry.restore(saved,resources,self.store,verified=valid and verified)
                    versions.append((record.parent_command_id,record.segment_id,saved.revision))
                    scanned+=1
                    if not valid or not verified: unresolved.append(self.registry.key(record))
                cursor=page.next_cursor
                if cursor is None: break
            if unresolved: return RecoveryStatus(False,scanned,'original targets require scoped evidence')
            self.store._finish_recovery(token=self.store._disposition_token,
                                         expected_versions=versions).result(2)
            self.registry.finish_recovery()
            return RecoveryStatus(True,scanned)
        except Exception as exc:
            return RecoveryStatus(False,scanned,f'{type(exc).__name__}: {exc}')

    def deadline(self, record):
        # Callback performs EX's immediate in-memory send revocation and queues its
        # normal priority terminal commit. It must not synchronously wait for SQL.
        if self.report_parent_deadline is None: return
        future=self.report_parent_deadline(record)
        with self._guard:
            self._deadline_reports={item for item in self._deadline_reports if not item.done()}
            self._deadline_reports.add(future)

    def _grant(self, key, transport, operation):
        saved=self.store.get_segment(parent_command_id=key[0],segment_id=key[1]).result(2)
        if saved is None or saved.record.goal_id!=key[2]: raise ValueError('original segment missing')
        return self.issuer.issue(segment=saved,transport=transport,operation=operation,ttl_sec=2)

    def _audit_cancel_attempt(self, key):
        try:
            for _ in range(3):
                saved=self.store.get_segment(parent_command_id=key[0],segment_id=key[1]).result(2)
                if saved is None: raise ValueError('original segment missing during cancel audit')
                try:
                    self.store.record_attempt(parent_command_id=key[0],segment_id=key[1],kind='cancel',
                                               expected_revision=saved.revision,at_monotonic_ns=self.clock_ns()).result(2)
                    return
                except SegmentConflict: continue
            raise SegmentConflict('cancel audit revision kept changing')
        except Exception as exc:
            with self.registry._lock:
                entry=self.registry._entries.get(key)
                if entry is not None:
                    entry.requires_reconciliation=True
                    entry.persistence_error=f'cancel audit failed: {type(exc).__name__}: {exc}'
                    self.registry._publish_barriers_locked()
            raise

    def _prepare_grant(self, key, transport, operation):
        grant=self._grant(key,transport,operation)
        if operation=='cancel_goal':
            # This worker may wait for SQL. The ROS lane only consumes the done
            # Future; a crash after native cancel entry cannot lose its intent.
            self._audit_cancel_attempt(key)
        return grant

    def tick(self, *, lane=None):
        if not self._tick_lock.acquire(blocking=False): return
        try:
            if self._closed: return
            now=self.clock_ns()
            with self.registry._lock:
                entries=tuple((key,entry,entry.source,entry.record,entry.cancel_requested)
                              for key,entry in self.registry._entries.items()
                              if entry.requires_reconciliation and (lane is None or lane==
                                  (entry.lane if entry.binding_active and entry.handle is not None else 'sensor')))
            for key,entry,source,record,cancel in entries:
                if entry.outcome in ('succeeded','aborted','canceled','rejected'): continue
                # Provider constructs/refreshes clients only here on the owning lane,
                # after releasing the registry lock. Grant SQL runs on the worker.
                try: transport=self.transport_provider(record,lane=lane)
                except Exception: continue
                if transport is None or not transport.view.ready: continue
                for operation in ('query_result','cancel_goal'):
                    if operation=='cancel_goal' and not cancel: continue
                    request_key=(key,operation)
                    state=self._requests.setdefault(request_key,dict(attempt=0,future=None,grant=None,
                                                                    deadline=0,next_at=0,transport=None))
                    previous=state['future']
                    if previous is not None:
                        if previous.done():
                            state['future']=None
                            if operation=='cancel_goal':
                                # A matching ACK is final for this attempt only; registry
                                # continues polling the original result independently.
                                if entry.cancel_state=='accepted': continue
                        elif now<state['deadline']: continue
                        else:
                            state['future']=None
                            state['next_at']=now+self.backoff_ns
                            if operation=='cancel_goal':
                                with self.registry._lock: entry.cancel_state='unknown'
                    if operation=='cancel_goal' and entry.cancel_state=='accepted': continue
                    if state['attempt']>=self.max_attempts or now<state['next_at']: continue
                    grant_future=state['grant']
                    if grant_future is None:
                        try: state['grant']=self._submit(lambda k=key,t=transport,o=operation:self._prepare_grant(k,t,o))
                        except RuntimeError: state['next_at']=now+self.backoff_ns
                        state['transport']=transport
                        continue
                    if not grant_future.done(): continue
                    state['grant']=None
                    try:
                        grant=grant_future.result()
                        if transport is not state['transport']: raise PermissionError('recovery transport replaced')
                    except Exception:
                        state['next_at']=now+self.backoff_ns
                        continue
                    # Count before entering native code: an exception is not proof
                    # that a network write did not happen and must consume budget.
                    state['attempt']+=1
                    if operation=='cancel_goal':
                        with self.registry._lock: entry.cancel_attempt=state['attempt']
                    try:
                        future=getattr(transport,operation)(grant,self.issuer)
                    except Exception:
                        state['next_at']=now+self.backoff_ns
                        if operation=='cancel_goal':
                            with self.registry._lock: entry.cancel_state='unknown'
                        continue
                    state['future']=future
                    state['deadline']=now+self.timeout_ns
                    kind=operation+':'+str(state['attempt'])
                    with self.registry._lock:
                        if entry.source is not source: continue
                        if operation=='cancel_goal':
                            entry.cancel_attempt=state['attempt']
                            entry.cancel_state='requested'
                        entry.futures[kind]=future
        finally: self._tick_lock.release()

    def drain(self, *, timeout=3):
        with self._guard: jobs=tuple(self._jobs | self._deadline_reports)
        if jobs:
            _,pending=wait(jobs,timeout=timeout)
            if pending: raise TimeoutError('recovery work still running')

    def close(self):
        with self._tick_lock: self._closed=True
        self._pool.shutdown(wait=True,cancel_futures=True)
        self.dispositions.close()
        if self.registry.recovery is self: self.registry.recovery=None
