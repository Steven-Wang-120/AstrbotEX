import dataclasses
import tempfile
import unittest
from pathlib import Path
from astrbot_ex.core.actions import segments
from astrbot_ex.core.actions.ledger import ActionLedger, OwnerBinding, StopEvidence
from astrbot_ex.core.actions.models import ActionCommand
from tests.test_segment_store import intent


class DispositionTest(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(getattr(segments,'FrameworkRecoveryDispositionService',None),
                             'framework must load committed, scoped evidence before disposition')
        self.temp=tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        root=Path(self.temp.name)
        self.store=segments.SQLiteSegmentStore(root/'segments.sqlite3'); self.addCleanup(self.store.close)
        self.ledger=ActionLedger(root/'parents.sqlite3'); self.addCleanup(self.ledger.close)
        self.record=intent()
        self.binding=OwnerBinding(self.record.owner_id,self.record.owner_generation)
        command=ActionCommand(command_id='parent',ex_session='business',goal_id='business-goal',goal_revision=1,
                              decision_id='decision',owner=self.binding.owner,plugin_generation=self.binding.generation,
                              action_id='arm.move.v2',operation='start',params={},lease_ms=10000)
        self.ledger.admit(command,['arm'],self.binding,task_id=self.record.task_id).result(2)
        self.store.record_intent(self.record).result(2)
        self.service=segments.FrameworkRecoveryDispositionService(self.store,self.ledger)
        self.addCleanup(self.service.close)

    def current(self): return self.store.get_segment(parent_command_id='parent',segment_id='s').result(2)

    def confirm(self, kind='ledger_stop_proof', reference=None, disposition='confirmed_stopped_without_result', saved=None):
        saved=self.current() if saved is None else saved
        return self.service.confirm_terminal(segment=saved,disposition=disposition,evidence_kind=kind,
                     evidence_ref=self.record.goal_id if reference is None else reference,
                     operator='framework-test',expected_revision=saved.revision).result(3)

    def proof(self, reference=None):
        self.ledger.report('parent',self.binding,'unknown',reason_code='lost-result').result(2)
        proof=StopEvidence('parent',True,'stop_window',reference or self.record.goal_id,
                           scope={'load':'unloaded','window_ms':500,'range_raw':2})
        self.ledger.reconcile_stop('parent',self.binding,proof).result(2)

    def test_nonempty_strings_and_parent_terminal_are_not_evidence(self):
        self.ledger.report('parent',self.binding,'unknown').result(2)
        with self.assertRaises(ValueError): self.confirm()
        for kind in ('ledger_terminal','operator_attestation','cancel_ack','ex_snapshot_stop'):
            with self.subTest(kind=kind):
                with self.assertRaises(ValueError): self.confirm(kind)
        self.assertEqual(self.current().recovery_disposition,'')

    def test_real_committed_ledger_proof_for_original_uuid_resolves_without_result(self):
        self.proof()
        saved=self.confirm()
        self.assertEqual(saved.recovery_disposition,'confirmed_stopped_without_result')
        self.assertEqual(saved.review_state,'pending')
        self.assertEqual(saved.disposition_evidence_ref,self.record.goal_id)
        self.assertEqual(saved.last_review.source,'framework:ledger_stop_proof')
        self.store.close()
        self.store=segments.SQLiteSegmentStore(self.store.path); self.addCleanup(self.store.close)
        self.assertEqual(self.current(),saved)

    def test_proof_for_different_goal_or_task_is_refused(self):
        self.proof('different-goal')
        with self.assertRaises(ValueError): self.confirm(reference='different-goal')
        self.assertEqual(self.current().recovery_disposition,'')

    def test_stale_revision_and_forged_identity_cannot_commit(self):
        self.proof()
        old=self.current()
        self.store.record_attempt(parent_command_id='parent',segment_id='s',kind='cancel',
                                   expected_revision=0,at_monotonic_ns=1).result(2)
        with self.assertRaises(ValueError): self.confirm(saved=old)
        wrong=dataclasses.replace(self.current(),record=dataclasses.replace(self.record,task_id='wrong'))
        with self.assertRaises(ValueError): self.confirm(saved=wrong)

    def test_terminal_evidence_is_loaded_from_committed_original_segment(self):
        with self.assertRaises(ValueError):
            self.confirm('control_node_terminal','outcome:0','confirmed_terminal')
        self.store.record_outcome(parent_command_id='parent',segment_id='s',outcome='succeeded',reason='original result',
                                   expected_revision=0,at_monotonic_ns=1).result(2)
        saved=self.confirm('control_node_terminal','outcome:1','confirmed_terminal')
        self.assertEqual(saved.review_state,'resolved')
        self.assertEqual(saved.disposition_evidence_kind,'control_node_terminal')
        parent=self.ledger.get('parent').result(2)
        self.assertEqual(parent.status,'admitted')
        self.assertEqual(parent.held_resources,('arm',))

    def test_void_does_not_create_result_or_stopping_evidence(self):
        old=self.current()
        saved=self.service.void(segment=old,reason='manual retirement',operator='operator',expected_revision=0).result(2)
        self.assertTrue(saved.voided)
        self.assertEqual(saved.review_state,'pending')
        self.assertEqual(saved.disposition_evidence_kind,'')
        self.assertEqual(saved.last_review.operator,'operator')


if __name__=='__main__': unittest.main()
