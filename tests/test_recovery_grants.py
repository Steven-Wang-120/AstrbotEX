import dataclasses
import importlib.util
import unittest
from unittest.mock import patch
from types import SimpleNamespace
from tests import test_segment_disposition as fixtures


class RecoveryGrantTest(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('astrbot_ex.core.environments.recovery'),
                             'framework original-target recovery authorization is missing')
        from astrbot_ex.core.environments import recovery
        self.m=recovery
        self.fixture=fixtures.DispositionTest()
        original_intent=fixtures.intent
        def action_intent():
            return dataclasses.replace(original_intent(),interface_type='control_msgs/action/FollowJointTrajectory')
        with patch.object(fixtures,'intent',side_effect=action_intent):
            self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.segment=self.fixture.current()
        self.clock=[1000]
        self.service=recovery.RecoveryAuthorizationService(self.fixture.ledger,self.fixture.store,
                                                           clock_ns=lambda:self.clock[0])
        self.transport=SimpleNamespace(view=recovery.RecoveryTransportView(
            transport_id='transport-1',session_id='new-session',environment_generation=9,binding_generation=2,
            endpoint_topic=self.segment.record.endpoint_topic,interface_type=self.segment.record.interface_type,
            ready=True))

    def issue(self, operation='cancel_goal'):
        return self.service.issue(segment=self.segment,transport=self.transport,operation=operation,ttl_sec=1)

    def test_original_identity_resources_and_current_transport_are_bound(self):
        grant=self.issue()
        self.assertEqual(grant.goal_id,self.segment.record.goal_id)
        self.assertEqual(grant.task_id,self.segment.record.task_id)
        self.assertEqual(grant.resources,('arm',))
        self.assertEqual(grant.session_id,'new-session')
        self.assertEqual(grant.allowed_operations,('cancel_goal',))
        calls=[]
        self.service.execute(grant,operation='cancel_goal',transport=self.transport,call=lambda:calls.append(grant.goal_id))
        self.assertEqual(calls,[self.segment.record.goal_id])
        with self.assertRaises(PermissionError): self.service.execute(grant,operation='send_goal',transport=self.transport,call=lambda:calls.append('WRONG'))
        self.assertEqual(len(calls),1)

    def test_copied_or_tampered_object_never_resolves_to_issued_grant(self):
        grant=self.issue()
        copied=dataclasses.replace(grant)
        with self.assertRaises(PermissionError): self.service.execute(copied,operation='cancel_goal',transport=self.transport,call=lambda:self.fail('native called'))
        object.__setattr__(grant,'task_id','forged')
        with self.assertRaises(PermissionError): self.service.execute(grant,operation='cancel_goal',transport=self.transport,call=lambda:self.fail('native called'))

    def test_expiry_rebinding_session_change_and_revocation_refuse_native(self):
        for change in ('expiry','binding','session','revoke'):
            with self.subTest(change=change):
                grant=self.issue()
                original=self.transport.view
                if change=='expiry': self.clock[0]=grant.expires_monotonic_ns
                elif change=='binding': self.transport.view=dataclasses.replace(original,binding_generation=original.binding_generation+1)
                elif change=='session': self.transport.view=dataclasses.replace(original,session_id='replaced')
                else: self.service.revoke(grant)
                with self.assertRaises(PermissionError): self.service.execute(grant,operation='cancel_goal',transport=self.transport,call=lambda:self.fail('native called'))
                self.transport.view=original; self.clock[0]=1000

    def test_query_cancel_only_and_no_matching_original_segment_refused(self):
        with self.assertRaises(ValueError): self.issue('send_goal')
        original=self.segment
        self.segment=dataclasses.replace(original,record=dataclasses.replace(original.record,task_id='wrong-task'))
        with self.assertRaises(ValueError): self.issue()
        self.segment=original
        self.transport.view=dataclasses.replace(self.transport.view,endpoint_topic='/different-controller')
        with self.assertRaises(ValueError): self.issue()

    def test_parent_terminal_does_not_prevent_limited_original_goal_query(self):
        self.fixture.ledger.report('parent',self.fixture.binding,'unknown').result(2)
        grant=self.issue('query_result')
        self.assertEqual(grant.allowed_operations,('query_result',))
        self.assertEqual(self.fixture.ledger.get('parent').result(2).held_resources,('arm',))

    def test_audit_progress_does_not_change_immutable_original_query_scope(self):
        self.fixture.store.record_attempt(parent_command_id='parent',segment_id='s',kind='cancel',
                                           expected_revision=0,at_monotonic_ns=1).result(2)
        grant=self.issue('query_result')
        self.assertEqual(grant.goal_id,self.segment.record.goal_id)
        self.assertEqual(grant.resources,('arm',))


if __name__=='__main__': unittest.main()
