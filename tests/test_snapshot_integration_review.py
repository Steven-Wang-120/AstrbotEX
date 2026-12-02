"""Real ledger, dispatcher, original targets and committed recovery proofs."""
import dataclasses
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from pathlib import Path

from astrbot_ex.core.actions.ledger import ActionLedger, StopEvidence
from astrbot_ex.core.actions.segments import SQLiteSegmentStore
from astrbot_ex.core.actions.snapshots import freeze_terminal_facts, terminal_snapshot_reader
from tests.test_b02_controlled_compose import ControlledCompositionFixture
from tests import test_terminal_snapshot as candidate
from tests.test_ros2_command_clients import NativeGoal
from tests.test_b02_controlled_compose import ACTION_ID, PLUGIN_ID


class LedgerSnapshotReviewTest(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/'ledger.sqlite3'
        self.ledger=ActionLedger(self.path)
        self.addCleanup(lambda:self.ledger.close() if self.ledger else None)
        self.ledger.admit(candidate.command('c1'),['arm'],candidate.BINDING,task_id='task').result(2)

    def test_identity_metadata_cannot_override_committed_snapshot_columns(self):
        facts=freeze_terminal_facts(None,now_ns=100,identity={
            'snapshot_id':'forged','parent_command_id':'foreign','status':'succeeded','event_seq':'900'})
        self.ledger.report('c1',candidate.BINDING,'unknown',snapshot=facts).result(2)
        saved=self.ledger.terminal_snapshot('c1').result(2)
        observed=terminal_snapshot_reader(self.ledger)(saved.snapshot_id).result(2)
        self.assertEqual(observed['snapshot_id'],saved.snapshot_id)
        self.assertEqual(observed['parent_command_id'],'c1')
        self.assertEqual(observed['status'],'unknown')
        self.assertEqual(observed['event_seq'],saved.event_seq)

    def test_direct_terminal_commit_has_a_missing_snapshot_and_same_event_reference(self):
        parent=self.ledger.report('c1',candidate.BINDING,'unknown').result(2)
        saved=self.ledger.terminal_snapshot('c1').result(2)
        self.assertIsNotNone(saved,'terminal must carry missing facts rather than silently omit its snapshot')
        self.assertEqual(parent.details.get('terminal_snapshot_id'),saved.snapshot_id)
        self.assertTrue(saved.missing_reason)

    def test_restart_unknown_gets_snapshot_in_its_recovery_transaction(self):
        self.ledger.close()
        self.ledger=ActionLedger(self.path)
        parent=self.ledger.get('c1').result(2)
        saved=self.ledger.terminal_snapshot('c1').result(2)
        self.assertIsNotNone(saved)
        self.assertEqual(saved.status,'unknown')
        self.assertEqual(parent.details.get('terminal_snapshot_id'),saved.snapshot_id)
        self.assertEqual(saved.event_seq,parent.event_seq)

    def test_canceling_reader_future_does_not_fault_ledger_callback(self):
        self.ledger.report('c1',candidate.BINDING,'unknown').result(2)
        saved=self.ledger.terminal_snapshot('c1').result(2)
        entered,release=threading.Event(),threading.Event()
        hold=self.ledger._submit(lambda conn:(entered.set(),release.wait(2)))
        self.assertTrue(entered.wait(1))
        try:
            result=terminal_snapshot_reader(self.ledger)(saved.snapshot_id)
            self.assertTrue(result.cancel())
        finally: release.set()
        hold.result(2)
        self.assertEqual(self.ledger.get('c1').result(2).status,'unknown')
        self.assertFalse(self.ledger.health.faulted)

    def test_snapshot_does_not_claim_an_uncommitted_stop_argument(self):
        proof=StopEvidence('c1',True,'stop_window','a'*32,
                           scope={'load':'unloaded','window_ms':500,'range_raw':2})
        self.ledger.report('c1',candidate.BINDING,'unknown',stop_evidence=proof).result(2)
        self.assertIsNone(self.ledger.stop_proof('c1',candidate.BINDING).result(2))
        self.assertNotIn('stop_evidence_ref',self.ledger.terminal_snapshot('c1').result(2).identity_dict)


class SnapshotOriginalTargetsTest(ControlledCompositionFixture):
    def setUp(self):
        super().setUp()
        self.store=SQLiteSegmentStore(self.root/'execution/ros_action_goals.sqlite3')
        self.addCleanup(self.store.close)
        self.enable_test_segment_store()
        self.environment.configure_controlled_recovery(self.store,self.ledger,self.dispatcher)
        self.start_parent()
        self.auth=self.issue()

    def test_parent_snapshot_references_two_original_segment_uuids(self):
        one=self.submit(self.request(self.auth))
        two=self.other_handle.send_controlled_goal(self.request(self.issue(port_id='arm_b'),segment_id='seg-2',port=False))
        parent=self.dispatcher.report('parent-1',self.binding,'unknown').result(3)
        saved=self.ledger.terminal_snapshot('parent-1').result(2)
        refs=getattr(saved,'target_refs',())
        self.assertEqual({ref.goal_id for ref in refs},{one.goal_id,two.goal_id})
        self.assertEqual(parent.details.get('terminal_snapshot_id'),saved.snapshot_id)
        events=self.ledger.events(after_seq=parent.event_seq-1).result(2)
        self.assertEqual(events[0].details.get('details',events[0].details).get('terminal_snapshot_id'),saved.snapshot_id)

    def test_parent_cannot_succeed_before_controlled_results_are_committed(self):
        self.submit(self.request(self.auth))
        with self.assertRaisesRegex(ValueError,'segment'):
            self.dispatcher.report('parent-1',self.binding,'succeeded').result(3)
        self.assertEqual(self.ledger.get('parent-1').result(2).status,'accepted')
        self.assertEqual(self.ledger.get('parent-1').result(2).held_resources,('arm_resource',))

    def test_late_sql_commit_is_required_before_parent_success_and_resource_release(self):
        ref=self.submit(self.request(self.auth))
        self.port.flush_one()
        sent=self.native_sent()[0]
        native=NativeGoal(sent.goal_id)
        sent.future.set_result(native)
        entered,release=threading.Event(),threading.Event()
        hold=self.store._submit(lambda conn:(entered.set(),release.wait(3)))
        self.assertTrue(entered.wait(1))
        try:
            native.result_future.set_result(SimpleNamespace(status=4,result=SimpleNamespace(ok=True)))
            self.assertEqual(ref.operation.state,'succeeded')
            with self.assertRaisesRegex(ValueError,'segment'):
                self.dispatcher.report('parent-1',self.binding,'succeeded').result(2)
        finally: release.set()
        hold.result(2)
        targets=self.environment.target_registry
        targets.tick(); targets.drain(timeout=2)
        parent=self.dispatcher.report('parent-1',self.binding,'succeeded').result(2)
        self.assertEqual(parent.held_resources,())
        saved=self.ledger.terminal_snapshot('parent-1').result(2)
        self.assertEqual(saved.target_refs[0].outcome,'succeeded')
        self.assertEqual(len(self.native_sent()),1)

    def test_freeze_failure_still_commits_parent_and_explicit_missing_snapshot(self):
        self.submit(self.request(self.auth))
        with patch.object(self.dispatcher,'_freeze_snapshot',return_value=None):
            self.dispatcher.report('parent-1',self.binding,'unknown').result(2)
        parent=self.ledger.get('parent-1').result(2)
        saved=self.ledger.terminal_snapshot('parent-1').result(2)
        self.assertEqual(parent.status,'unknown')
        self.assertEqual(parent.details['terminal_snapshot_id'],saved.snapshot_id)
        self.assertTrue(saved.missing_reason)
        self.assertEqual(parent.held_resources,('arm_resource',))

    def test_snapshot_read_uses_cached_targets_without_registry_lock(self):
        self.submit(self.request(self.auth))
        original=self.environment.target_registry._lock
        class NoLock:
            def __enter__(self): raise AssertionError('dispatcher snapshot must not acquire registry lock')
            def __exit__(self,*args): pass
        self.environment.target_registry._lock=NoLock()
        try:
            parent=self.dispatcher.report('parent-1',self.binding,'unknown').result(2)
            self.assertTrue(parent.details['terminal_snapshot_id'])
        finally: self.environment.target_registry._lock=original

    def test_partial_target_stop_proof_cannot_release_other_unresolved_segments(self):
        first=self.submit(self.request(self.auth))
        self.other_handle.send_controlled_goal(self.request(self.issue(port_id='arm_b'),segment_id='seg-2',port=False))
        self.port.flush_one(); self.other_port.flush_one()
        proof=StopEvidence('parent-1',True,'stop_window',first.goal_id,
                           scope={'load':'unloaded','window_ms':500,'range_raw':2})
        parent=self.dispatcher.report('parent-1',self.binding,'failed',stop_evidence=proof).result(2)
        self.assertEqual(parent.status,'unknown')
        self.assertEqual(parent.held_resources,('arm_resource',))
        self.assertFalse(self.dispatcher._gate)
        self.assertIsNone(self.ledger.stop_proof('parent-1',self.binding).result(2))

    def test_real_snapshot_reader_resolves_original_target_stop_with_gate_closed(self):
        ref=self.submit(self.request(self.auth))
        proof=StopEvidence('parent-1',True,'stop_window',ref.goal_id,
                           scope={'load':'unloaded','window_ms':500,'range_raw':2})
        self.dispatcher.report('parent-1',self.binding,'failed',stop_evidence=proof).result(3)
        saved=self.ledger.terminal_snapshot('parent-1').result(2)
        segment=self.store.get_segment(parent_command_id='parent-1',segment_id='seg-1').result(2)
        confirmed=self.environment.recovery.dispositions.confirm_terminal(
            segment=segment,disposition='confirmed_stopped_without_result',evidence_kind='ex_snapshot_stop',
            evidence_ref=saved.snapshot_id,operator='framework-review',expected_revision=segment.revision).result(3)
        self.assertEqual(confirmed.recovery_disposition,'confirmed_stopped_without_result')
        self.assertFalse(self.dispatcher._gate)
        self.assertEqual(self.native_sent(),[])
        recovered=self.environment.recovery.recover_async().result(3)
        self.assertTrue(recovered.complete)
        self.assertFalse(self.dispatcher._gate)
        self.assertEqual(self.ledger.get('parent-1').result(2).status,'failed')
        self.assertEqual(self.ledger.terminal_snapshot('parent-1').result(2).snapshot_id,saved.snapshot_id)


class AdmissionRejectionReviewTest(ControlledCompositionFixture):
    def test_unresolved_rejection_closes_gate_before_ledger_wait(self):
        self.store=SQLiteSegmentStore(self.root/'execution/ros_action_goals.sqlite3')
        self.addCleanup(self.store.close)
        self.enable_test_segment_store()
        self.environment.configure_controlled_recovery(self.store,self.ledger,self.dispatcher)
        entered,release=threading.Event(),threading.Event()
        observed=[]
        original=self.ledger.report
        def paused_report(*args,**kwargs):
            if args[2]=='unknown':
                observed.append((self.dispatcher._gate,self.dispatcher.blocked))
                entered.set()
                if not release.wait(3): raise TimeoutError('unknown commit latch')
            return original(*args,**kwargs)
        def callback(command):
            self.submit(self.request(self.issue(command.command_id)))
            self.port.flush_one()
            return 'rejected'
        self.plugin.on_action_command=callback
        command=dict(schema_version=1,command_id='parent-1',ex_session='biz-session',goal_id='goal-1',
                     goal_revision=1,decision_id='decision-1',owner=PLUGIN_ID,plugin_generation=self.binding.generation,
                     action_id=ACTION_ID,operation='start',params={},lease_ms=60000)
        with patch.object(self.ledger,'report',side_effect=paused_report):
            try:
                self.dispatcher.start(command).result(3)
                self.assertTrue(entered.wait(2))
                self.assertEqual(observed,[(False,True)],'uncertainty must fence admission before waiting for COMMIT')
                self.assertEqual(len(self.native_sent()),1)
            finally: release.set()
            self.dispatcher._enqueue(lambda:None,priority=True).result(3)
        parent=self.ledger.get('parent-1').result(2)
        self.assertEqual((parent.status,parent.held_resources),('unknown',('arm_resource',)))

    def test_callback_rejection_after_a_native_goal_cannot_release_its_resource(self):
        self.store=SQLiteSegmentStore(self.root/'execution/ros_action_goals.sqlite3')
        self.addCleanup(self.store.close)
        self.enable_test_segment_store()
        self.environment.configure_controlled_recovery(self.store,self.ledger,self.dispatcher)
        sent=[]
        def callback(command):
            ref=self.submit(self.request(self.issue(command.command_id)))
            self.port.flush_one()
            sent.append(ref.goal_id)
            return 'rejected'
        self.plugin.on_action_command=callback
        command=dict(schema_version=1,command_id='parent-1',ex_session='biz-session',goal_id='goal-1',
                     goal_revision=1,decision_id='decision-1',owner=PLUGIN_ID,plugin_generation=self.binding.generation,
                     action_id=ACTION_ID,operation='start',params={},lease_ms=60000)
        self.dispatcher.start(command).result(2)
        end=time.monotonic()+2
        while time.monotonic()<end:
            parent=self.ledger.get('parent-1').result(2)
            if parent.status in ('rejected','unknown'): break
            time.sleep(.005)
        self.assertEqual(len(sent),1)
        self.assertEqual(len(self.native_sent()),1)
        self.assertEqual(parent.status,'unknown')
        self.assertEqual(parent.held_resources,('arm_resource',))
        self.assertFalse(self.dispatcher._gate)

