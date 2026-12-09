"""Manager-owned original target facts. Registry lock protects memory only.

Native operations are selected under the lock and performed after release on the
existing ROS lane. Durable facts go to a separate bounded framework worker; no
callback waits for SQL. History is never owned or deleted by a port/facade.
"""
from __future__ import annotations
import queue
import json
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class TargetSnapshot:
    parent_command_id: str
    segment_id: str
    goal_id: str
    phase: str
    requires_reconciliation: bool
    accepted: bool | None
    outcome: str
    reason: str
    resources: tuple[str,...]
    cancel_state: str
    binding_active: bool
    persistence_error: str


@dataclass(frozen=True, slots=True)
class _CancelWrite:
    key: tuple
    future: Future


class _Target:
    def __init__(self, record, operation, resources, store, lane):
        self.record,self.operation,self.resources,self.store=record,operation,tuple(resources),store
        self.lane=lane
        self.original_native=operation._port.native if operation is not None else None
        self.source=object()
        self.phase='known_not_submitted'
        self.requires_reconciliation=False
        self.accepted=None
        self.outcome=self.reason=self.persistence_error=''
        self.committed_outcome=''
        self.binding_active=True
        self.handle=None
        self.futures={}
        self.cancel_state='not_requested'
        self.cancel_requested=False
        self.deadline_reported=False
        self.is_restored=False
        self.parent_done=False
        self.dirty_fact=None
        self.persist_retries=0
        self.pending_writes=0
        self.retained_futures=[]


class TargetRegistry:
    def __init__(self, manager, *, capacity=4096, write_queue_size=128, clock_ns=time.monotonic_ns):
        self.manager=manager
        self.clock_ns=clock_ns
        self._lock=threading.RLock()
        self._entries={}
        self._barrier_view=(False,frozenset())
        self._snapshot_refs={}
        self._boot_barrier=False
        self.recovery=None
        self._capacity=capacity
        self._writes=queue.Queue(write_queue_size)
        self._worker=None
        self._closed=False
        self._pending=0
        self._drained=threading.Condition(self._lock)

    @staticmethod
    def key(record): return (record.parent_command_id,record.segment_id,record.goal_id)

    @staticmethod
    def _snapshot(entry):
        record=entry.record
        return TargetSnapshot(record.parent_command_id,record.segment_id,record.goal_id,
                              entry.phase,entry.requires_reconciliation,entry.accepted,
                              entry.outcome,entry.reason,entry.resources,entry.cancel_state,
                              entry.binding_active,entry.persistence_error)

    def get(self, parent_command_id, segment_id, goal_id):
        with self._lock:
            entry=self._entries.get((parent_command_id,segment_id,goal_id))
            return None if entry is None else self._snapshot(entry)

    def snapshots(self):
        with self._lock: return tuple(self._snapshot(item) for item in self._entries.values())

    def parent_settled(self, parent_id):
        with self._lock:
            for target in self._entries.values():
                if target.record.parent_command_id == parent_id:
                    target.parent_done = True
            self._publish_barriers_locked()

    def _publish_barriers_locked(self):
        retired = [key for key,item in self._entries.items()
                   if item.parent_done and not item.requires_reconciliation
                   and item.committed_outcome in ('succeeded','aborted','canceled','rejected','not_submitted')
                   and not (item.pending_writes or item.futures or item.retained_futures or item.dirty_fact
                            or item.persistence_error)]
        for key in retired[:-10]:
            del self._entries[key]
        from ..actions.snapshots import SnapshotTargetRef
        grouped={}
        for entry in self._entries.values():
            record=entry.record
            grouped.setdefault(record.parent_command_id,[]).append(SnapshotTargetRef(
                record.segment_id,record.goal_id,record.owner_id,record.owner_generation,record.task_id,
                entry.committed_outcome,entry.requires_reconciliation))
        self._snapshot_refs={parent:tuple(refs) for parent,refs in grouped.items()}
        unresolved=[entry for entry in self._entries.values() if entry.requires_reconciliation]
        self._barrier_view=(self._boot_barrier or any(not entry.resources for entry in unresolved),
                            frozenset(resource for entry in unresolved for resource in entry.resources))

    def blocking_for_cached(self, resources):
        # Immutable publication: safe in the final D-locked send guard without
        # acquiring the registry lock, calling back or waiting for another thread.
        global_block,affected=self._barrier_view
        return global_block or (bool(affected) if not resources else bool(affected.intersection(resources)))

    def snapshot_refs_cached(self,parent_command_id):
        """Immutable committed facts; safe under dispatcher lock, no SQL/registry lock."""
        return self._snapshot_refs.get(parent_command_id,())

    def blocking_for(self, resources):
        return self.blocking_for_cached(resources)

    def register(self, record, operation, resources, store, lane):
        key=self.key(record)
        with self._lock:
            if self._closed or len(self._entries)>=self._capacity:
                raise RuntimeError('target registry closed or full')
            if key in self._entries:
                if self._entries[key].operation is operation: return key,self._entries[key].source
                raise ValueError('original target already registered')
            if self.blocking_for(resources): raise ValueError('previous target requires reconciliation')
            target=_Target(record,operation,resources,store,lane)
            self._entries[key]=target
            self._publish_barriers_locked()
            return key,target.source

    def begin_recovery(self):
        with self._lock:
            self._boot_barrier=True
            self._publish_barriers_locked()

    def restore(self, saved, resources, store, *, verified=False):
        key=self.key(saved.record)
        with self._lock:
            entry=self._entries.get(key)
            if entry is None:
                if len(self._entries)>=self._capacity: raise RuntimeError('target registry full')
                entry=_Target(saved.record,None,resources,store,'sensor')
                self._entries[key]=entry
            elif entry.record!=saved.record:
                raise ValueError('original target identity changed')
            entry.is_restored=True
            entry.outcome=saved.outcome
            entry.committed_outcome=saved.outcome
            # A durable cancel attempt is still an intent to cancel the original
            # target after a crash. An ACK was never proof of a terminal result.
            if not verified and saved.last_attempt=='cancel' and saved.attempt_seq>0:
                entry.cancel_requested=True
                if entry.cancel_state not in ('requested','accepted'):
                    entry.cancel_state='queued'
            entry.binding_active=False
            entry.requires_reconciliation=not verified
            entry.phase='reconciled' if verified else 'requires_reconciliation'
            self._publish_barriers_locked()

    def finish_recovery(self, *, retire_restored=False):
        with self._lock:
            if retire_restored:
                # The writer's fenced current-work set is empty. Only forget restored targets;
                # live operations and pending writes remain owned by the current runtime.
                for key, entry in tuple(self._entries.items()):
                    if entry.is_restored and entry.operation is None and not entry.pending_writes and not entry.dirty_fact:
                        del self._entries[key]
            if any(entry.requires_reconciliation for entry in self._entries.values()):
                raise ValueError('original targets still require reconciliation')
            self._boot_barrier=False
            self._publish_barriers_locked()

    def recovery_lane(self, record):
        with self._lock:
            entry=self._entries.get(self.key(record))
            return entry.lane if entry is not None and entry.binding_active and entry.handle is not None else 'sensor'

    def live_handle(self, record, *, lane=None):
        with self._lock:
            entry=self._entries.get(self.key(record))
            if (entry is None or not entry.binding_active or entry.handle is None or entry.operation is None
                    or (lane is not None and lane!=entry.lane)):
                return None
            operation,handle,source,native=entry.operation,entry.handle,entry.source,entry.original_native
        port=operation._port
        # Never acquire a port lock while holding the registry lock.
        with port.lock:
            if (port.closed or port.facade.closed or port.native is not native
                    or port.generation!=record.environment_generation
                    or port.binding_generation!=record.binding_generation): return None
        return handle,source

    def _apply_protocol_metadata(self, key, source, *, accepted=None, response=None):
        with self._lock:
            entry=self._entries.get(key)
            operation=entry.operation if entry is not None and entry.source is source else None
            original_outcome=entry.outcome if entry is not None else ''
        if operation is None: return
        with operation._port.lock:
            if getattr(operation,'_target_source',None) is not source: return
            if accepted is not None: operation.accepted=accepted
            if response is not None:
                state={4:'succeeded',5:'canceled',6:'aborted'}.get(int(response.status),'unknown')
                if original_outcome not in ('succeeded','aborted','canceled','rejected') or original_outcome==state:
                    operation.result_status=int(response.status)
                    operation._result=response.result
            # Keep already-published unknown/expired operation state immutable.
            # Protocol metadata is appended only to this original operation object.

    def _apply_cancel_state(self, key, source, state):
        with self._lock:
            entry=self._entries.get(key)
            operation=entry.operation if entry is not None and entry.source is source else None
        if operation is not None:
            with operation._port.lock:
                if getattr(operation,'_target_source',None) is source: operation.cancel_state=state

    def request_cancel(self, key):
        with self._lock:
            entry=self._entries.get(key)
            if entry is None: raise KeyError(key)
            if entry.cancel_requested and entry.cancel_state in ('queued','requested','accepted'): return
            entry.cancel_requested=True
            entry.cancel_state='queued'

    def prepare_cancel(self, key):
        """Bounded, nonblocking submission; the lane must await this COMMIT receipt.

        No SQL or external callback is run while holding the registry/port lock.
        Historical in-memory contract fixtures have no journal query API.
        """
        future=Future()
        future.set_running_or_notify_cancel()
        failure=None
        with self._lock:
            entry=self._entries[key]
            if not hasattr(entry.store,'get_segment'):
                pass
            elif self._closed:
                failure=RuntimeError('registry closed before cancel intent was persisted')
            else:
                if self._worker is None:
                    self._worker=threading.Thread(target=self._persist,name='b03-target-facts',daemon=True)
                    self._worker.start()
                try:
                    self._writes.put_nowait(_CancelWrite(key,future))
                    self._pending+=1
                    entry.pending_writes+=1
                    return future
                except queue.Full:
                    failure=RuntimeError('bounded cancel intent queue full')
            if failure is not None:
                entry.requires_reconciliation=True
                entry.persistence_error=str(failure)
                self._publish_barriers_locked()
        if failure is not None: future.set_exception(failure)
        else: future.set_result(None)
        return future

    def submitted(self, key, source, future):
        with self._lock:
            entry=self._entries[key]
            if entry.source is not source: return
            entry.phase='submitted_active'
            entry.futures['ack']=future

    def watch(self, key, source, kind, future):
        with self._lock:
            entry=self._entries.get(key)
            if entry is not None and entry.source is source:
                entry.futures[kind]=future
                if kind=='cancel':
                    entry.cancel_state='requested'
                    entry.cancel_requested=True

    def observe_ack(self, key, source, handle, result_future=None):
        with self._lock:
            entry=self._entries.get(key)
            if entry is None or entry.source is not source: return
            entry.accepted=bool(handle.accepted)
            entry.futures.pop('ack',None)
            if handle.accepted:
                entry.handle=handle
                if result_future is not None: entry.futures['result']=result_future

    def finish(self, key, source, state, reason, *, entered):
        terminal=('succeeded','aborted','canceled','rejected')
        with self._lock:
            entry=self._entries.get(key)
            if entry is None or entry.source is not source: return
            if entry.outcome in terminal:
                if state not in terminal: return  # stale transport uncertainty is not a result revision
                if state!=entry.outcome:
                    entry.requires_reconciliation=True
                    entry.reason='conflicting protocol result: '+state
                    self._publish_barriers_locked()
                    self._queue_write_locked(key,state,reason or '')
                    return
            if state=='unknown':
                entry.requires_reconciliation=True
                entry.phase='requires_reconciliation'
            elif not entered:
                entry.phase='known_not_submitted'
            if entry.outcome not in terminal:
                entry.outcome=state if entered else 'not_submitted'
                entry.reason=reason or ''
            self._publish_barriers_locked()
            if entered: self._queue_write_locked(key,entry.outcome,entry.reason)

    def binding_revoked(self, key, source, *, entered):
        with self._lock:
            entry=self._entries.get(key)
            if entry is None or entry.source is not source: return
            entry.binding_active=False
            if entered:
                entry.requires_reconciliation=True
                entry.phase='requires_reconciliation'
            self._publish_barriers_locked()

    def _queue_write_locked(self, key, outcome, reason):
        entry=self._entries[key]
        if not hasattr(entry.store,'get_segment'): return  # historical test-only stores
        if self._closed:
            entry.requires_reconciliation=True
            entry.persistence_error='registry closed before fact was persisted'
            self._publish_barriers_locked()
            return
        if self._worker is None:
            self._worker=threading.Thread(target=self._persist,name='b03-target-facts',daemon=True)
            self._worker.start()
        try:
            self._writes.put_nowait((key,outcome,reason))
            if entry.dirty_fact==(outcome,reason): entry.dirty_fact=None
            self._pending+=1
            entry.pending_writes+=1
        except queue.Full:
            entry.requires_reconciliation=True
            entry.persistence_error='bounded fact queue full; original Future/fact retained'
            entry.dirty_fact=(outcome,reason)
            self._publish_barriers_locked()

    def _persist(self):
        while True:
            item=self._writes.get()
            if item is None: return
            if isinstance(item,_CancelWrite):
                self._persist_cancel(item)
                continue
            key,outcome,reason=item
            with self._lock:
                entry=self._entries[key]
                store=entry.store
            saved=None
            try:
                saved=store.get_segment(parent_command_id=key[0],segment_id=key[1]).result(2)
                if saved is None: raise ValueError('durable original segment missing')
                with self._lock:
                    entry.committed_outcome=saved.outcome
                    self._publish_barriers_locked()
                if saved.outcome==outcome and saved.outcome_reason==reason: continue
                # A late generic timeout must not undo a definite result already saved.
                if saved.outcome in ('succeeded','aborted','canceled','rejected') and outcome not in ('succeeded','aborted','canceled','rejected'):
                    continue
                store.record_outcome(parent_command_id=key[0],segment_id=key[1],outcome=outcome,
                                     reason=reason,expected_revision=saved.revision,
                                     at_monotonic_ns=time.monotonic_ns()).result(2)
                with self._lock:
                    entry.committed_outcome=outcome
                    self._publish_barriers_locked()
            except Exception as exc:
                audited=False
                if (saved is not None and saved.outcome in ('succeeded','aborted','canceled','rejected')
                        and outcome in ('succeeded','aborted','canceled','rejected') and outcome!=saved.outcome):
                    try:
                        after=store.get_segment(parent_command_id=key[0],segment_id=key[1]).result(2)
                        audited=(after is not None and after.last_review is not None
                                 and after.last_review.verdict=='conflicting_outcome'
                                 and json.loads(after.last_review.basis).get('received')==outcome)
                    except Exception: audited=False
                with self._lock:
                    entry.requires_reconciliation=True
                    entry.persistence_error=('contradictory protocol result durably audited' if audited
                                             else f'{type(exc).__name__}: {exc}')
                    if not audited:
                        entry.dirty_fact=(outcome,reason)
                        entry.persist_retries+=1
                    self._publish_barriers_locked()
            else:
                with self._lock:
                    if (entry.outcome,entry.reason)==(outcome,reason):
                        entry.persistence_error=''
                        entry.persist_retries=0
            finally:
                with self._drained:
                    self._pending-=1
                    entry.pending_writes-=1
                    if not entry.pending_writes and entry.dirty_fact is None and not entry.persistence_error:
                        entry.retained_futures.clear()
                    self._publish_barriers_locked()
                    self._drained.notify_all()

    def _persist_cancel(self, item):
        from ..actions.segments import SegmentConflict
        key=item.key
        with self._lock: entry=self._entries[key]
        try:
            for _ in range(3):
                saved=entry.store.get_segment(parent_command_id=key[0],segment_id=key[1]).result(2)
                if saved is None or saved.record.goal_id!=key[2]:
                    raise ValueError('durable original cancel target missing')
                try:
                    entry.store.record_attempt(parent_command_id=key[0],segment_id=key[1],kind='cancel',
                        expected_revision=saved.revision,at_monotonic_ns=self.clock_ns()).result(2)
                    break
                except SegmentConflict: continue
            else: raise SegmentConflict('cancel audit revision kept changing')
        except Exception as exc:
            with self._lock:
                entry.requires_reconciliation=True
                entry.persistence_error=f'cancel audit failed: {type(exc).__name__}: {exc}'
                self._publish_barriers_locked()
            item.future.set_exception(exc)
        else:
            with self._lock: entry.cancel_requested=True
            item.future.set_result(None)
        finally:
            with self._drained:
                self._pending-=1
                entry.pending_writes-=1
                self._drained.notify_all()

    def _retry_dirty(self):
        with self._lock:
            dirty=tuple((key,entry.store) for key,entry in self._entries.items()
                        if entry.dirty_fact is not None and entry.persist_retries<3)
        for key,store in dirty:
            health=getattr(store,'health',None)
            if health is not None and (health.closed or health.faulted): continue
            with self._lock:
                entry=self._entries[key]
                if entry.dirty_fact is not None and not self._closed:
                    self._queue_write_locked(key,*entry.dirty_fact)

    def tick(self, *, lane=None):
        # Poll retained Futures rather than relying on a bounded callback event
        # queue that could drop a terminal fact. No Future here is awaited.
        self._retry_dirty()
        work=[]
        deadlines=[]
        now=self.clock_ns()
        with self._lock:
            for key,entry in self._entries.items():
                if (not entry.is_restored and not entry.deadline_reported and entry.operation is not None
                        and entry.outcome not in ('succeeded','aborted','canceled','rejected','not_submitted')
                        and now>=entry.record.deadline_monotonic_ns
                        and (lane is None or lane==entry.lane or not entry.binding_active)):
                    entry.deadline_reported=True
                    deadlines.append((entry.operation,entry.record))
                for kind,future in tuple(entry.futures.items()):
                    # An ACK can require get_result_async() on its original
                    # client. Leave it for that client's live framework lane.
                    if (kind=='ack' and entry.binding_active and lane is not None
                            and lane!=entry.lane):
                        continue
                    if future.done():
                        entry.futures.pop(kind,None)
                        entry.retained_futures.append(future)
                        work.append((key,entry.source,kind,future))
        for operation,record in deadlines:
            operation._port._expire_controlled_deadline(operation)
            if self.recovery is not None: self.recovery.deadline(record)
        for key,source,kind,future in work:
            try:
                response=future.result()  # already done, never a wait
                if kind=='ack':
                    if bytes(response.goal_id.uuid).hex()!=key[2]:
                        raise ValueError('original goal ACK identity mismatch')
                    with self._lock:
                        entry=self._entries[key]
                        # A public timeout does not revoke the original accepted
                        # handle. Retain its result stream even when earlier
                        # original-UUID query attempts have already exhausted.
                        normal=(entry.binding_active
                                and (lane is None or lane==entry.lane))
                    result_future=response.get_result_async() if response.accepted and normal else None
                    self.observe_ack(key,source,response,result_future)
                    self._apply_protocol_metadata(key,source,accepted=bool(response.accepted))
                    if not response.accepted: self.finish(key,source,'rejected','goal_rejected_by_server',entered=True)
                elif kind=='result' or kind.startswith('query_result:'):
                    outcome={4:'succeeded',5:'canceled',6:'aborted'}.get(int(response.status),'unknown')
                    self._apply_protocol_metadata(key,source,response=response)
                    self.finish(key,source,outcome,'' if outcome!='unknown' else 'unexpected_result_status',entered=True)
                elif kind=='cancel' or kind.startswith('cancel_goal:'):
                    matches=any(bytes(item.goal_id.uuid).hex()==key[2] for item in response.goals_canceling)
                    with self._lock:
                        entry=self._entries[key]
                        current_attempt=getattr(entry,'cancel_attempt',0)
                        attempt=int(kind.split(':')[1]) if ':' in kind else 0
                        if entry.source is source and attempt==current_attempt:
                            entry.cancel_state='accepted' if response.return_code==0 and matches else 'rejected'
                            cancel_state=entry.cancel_state
                        else: cancel_state=None
                    if cancel_state is not None: self._apply_cancel_state(key,source,cancel_state)
            except Exception as exc:
                self.finish(key,source,'unknown',f'{kind}_failed: {exc}',entered=True)

        if self.recovery is not None:
            self.recovery.tick(lane=lane)

    def drain(self, *, timeout=2, _allow_unpersisted=False):
        end=time.monotonic()+timeout
        while True:
            self._retry_dirty()
            with self._drained:
                if not self._pending:
                    dirty=any(entry.dirty_fact is not None for entry in self._entries.values())
                    if dirty and not _allow_unpersisted:
                        raise RuntimeError('original facts retained but not durably saved; recovery remains blocked')
                    return
                remaining=end-time.monotonic()
                if remaining<=0: raise TimeoutError('target facts still being persisted')
                self._drained.wait(remaining)

    def close(self, *, timeout=3):
        with self._lock:
            if self._closed and (self._worker is None or not self._worker.is_alive()): return
        # SQL failure cannot invent a terminal fact. Retain the visible blocked
        # target and its original durable intent; shutdown still has a bound.
        self.drain(timeout=timeout,_allow_unpersisted=True)
        with self._lock:
            self._closed=True
            worker=self._worker
        if worker is not None:
            self._writes.put(None,timeout=timeout)
            worker.join(timeout)
            if worker.is_alive(): raise TimeoutError('target fact writer still running')
