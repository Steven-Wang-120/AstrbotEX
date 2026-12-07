"""A refused bound action is reported durably only after verified stop."""
import threading
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests.wiring_fixture import WiringFixture
from tests.test_decision_service import wait_for


class BoundRejectionTests(WiringFixture):
    def prepare(self, *, reject=True):
        self.execute()
        self.s.backend.primitive_only = True
        provider = Mock()
        provider.bind_task.side_effect = lambda payload: dict(state='ready', owner='arm',
            action_id='arm.move.v1', params=payload['parameters']['arm.move.v1'], dispatch_only=False)
        calls = [0]
        def execution(binding):
            calls[0] += 1
            if reject and calls[0] > 1:
                error = ValueError('joint_start_feedback_unavailable')
                error.details = dict(expected_position_raw=440, observed_position_raw=None)
                raise error
            return binding['params']
        provider.execution_params.side_effect = execution
        self.s._text_primitives = SimpleNamespace(provider=provider)
        self.bind()

    def test_unsent_rejection_waits_for_stop_then_publishes_exact_failure(self):
        self.prepare()
        entered, release = threading.Event(), threading.Event()
        original = self.s.actions.stop_actions
        def stop(*args, **kwargs):
            entered.set()
            if not release.wait(3):
                raise TimeoutError('stop fixture was not released')
            return original(*args, **kwargs)
        try:
            with patch.object(self.s.actions, 'stop_actions', side_effect=stop):
                self.assertTrue(self.submit()['ok'])
                self.assertTrue(entered.wait(2), self.diagnostics())
                self.assertIsNone(self.c.journal.snapshot()['feedback'])
                self.assertEqual(self.owners['arm'].commands, [])
                release.set()
                self.assertTrue(wait_for(lambda: self.c.journal.snapshot()['feedback'] is not None), self.diagnostics())
            fact = self.c.journal.snapshot()['feedback']
            self.assertEqual((fact['status'],fact['reason_code']), ('failed','bound_dispatch_rejected'))
            self.assertEqual(fact['details']['terminal_evidence']['commands'], [])
            self.assertTrue(fact['details']['stop_evidence']['stopped'])
            rejection = fact['details']['decision_rejection']
            self.assertEqual(rejection['failure_code'], 'joint_start_feedback_unavailable')
            self.assertFalse(rejection['motion_admitted'])
            self.assertEqual(rejection['failure_details']['expected_position_raw'], 440)
            self.assertEqual(self.server.action_ledger.list_commands().result(1), ())
            self.assertEqual(self.s.goals.phase,'idle')
        finally:
            release.set()

    def test_admitted_action_cannot_be_reported_as_unsent(self):
        self.prepare(reject=False)
        self.assertTrue(self.submit()['ok'])
        self.assertTrue(self.owners['arm'].started.wait(2),self.diagnostics())
        snapshot = self.s._dispatch_snapshot
        pipeline = self.s._task_primitive
        self.assertFalse(self.s._reject_bound_dispatch(snapshot,pipeline,ValueError('late_failure')))
        self.assertEqual(len(self.owners['arm'].commands),1)
        self.assertIsNone(self.c.journal.snapshot()['feedback'])
