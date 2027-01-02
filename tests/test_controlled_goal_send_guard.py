"""B03 step 2: a controlled port refuses the legacy entry; one guard owns every send.

The client under test is ``_CommandPort`` behind ``RosActionClientHandle``. Two
invariants are proven, with in-memory test doubles and no ROS process:

* a port declared ``controlled.enabled: true`` cannot enqueue through the legacy
  ``send_goal`` entry (and the legacy path still works on every other port);
* a controlled send reaches ``native.send_goal_async`` only from inside
  ``SendGuard.execute_send``, after ``server_is_ready`` returned True. A revocation
  that happens before that call leaves the native endpoint untouched.

TEST-DOUBLE ONLY: the guard, verifier and segment store below are fakes. A green run
does not prove that a real parent authorization was issued, persisted or verified; it
proves the client-side gate cannot be bypassed and cannot be raced past. The guard is
wired exactly as production will wire it (``CommandContractSeams.send_guard``), and the
authorization is a real framework-minted object from the frozen v2 contract.
"""
from __future__ import annotations
from tests.segment_test_helpers import completed

import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from astrbot_ex.core.environments.command_contract import (
    CommandContractSeams,
    ControlledGoalRequest,
    ControlledSendFacts,
    Deadline,
    SendPermitRejected,
    VerificationDecision,
    _issue_for_framework,
    derive_goal_id,
)
from astrbot_ex.core.environments.manager import EnvironmentManager
from astrbot_ex.core.environments.plugin_api import PluginRosFacade, RosPublishResult
from astrbot_ex.core.event_bus import EventBus
from astrbot_ex.core.topic_bus import TopicBus
from tests.test_controlled_goal_entry import (
    FakeGoalUUID,
    FakeSegmentStore,
    FakeVerifier,
)
from tests.test_environments import finish
from tests.test_ros2_command_clients import CommandAdapter, NativeGoal

SESSION = 'b03-send-guard-session'
_UNSET = object()

#: ``arm`` is controlled; ``legacy`` declares nothing; ``almost`` explicitly disables
#: the policy; ``stop`` is an uncontrolled service port (a controlled service is
#: refused by parse_ports, so it must keep the legacy lane).
PORTS = [
    {'id': 'arm', 'direction': 'action',
     'message_types': ['fixture_control/action/MoveJoints'],
     'default_topic': '/fixture_control/move_joints', 'response_timeout_sec': 30,
     'controlled': {'enabled': True, 'actions': [
         {'action_id': 'adapter.base_raw.v1', 'resources': ['fixture_arm.arm_base']}]}},
    {'id': 'legacy', 'direction': 'action',
     'message_types': ['fixture_control/action/MoveJoints'],
     'default_topic': '/fixture_control/legacy_joints', 'response_timeout_sec': 30},
    {'id': 'almost', 'direction': 'action',
     'message_types': ['fixture_control/action/MoveJoints'],
     'default_topic': '/fixture_control/almost_joints', 'response_timeout_sec': 30,
     'controlled': {'enabled': False, 'actions': []}},
    {'id': 'stop', 'direction': 'service',
     'message_types': ['fixture_control/srv/Stop'],
     'default_topic': '/fixture_control/stop', 'safety_stop': True},
]


class RecordingGuard:
    """Test double for ``SendGuard``: the only object allowed to start a send.

    ``execute_send`` runs the supplied send callback exactly like the real service
    does. ``refuse`` raises before the callback, ``crash`` raises an ordinary error,
    and ``returns`` models a malformed guard that returns a non-future without ever
    calling the callback.
    """

    def __init__(self, *, refuse=False, crash=None, returns=_UNSET):
        self.refuse = refuse
        self.crash = crash
        self.returns = returns
        self.calls = []
        self.sent = 0

    def execute_send(self, facts, send):
        self.calls.append(facts)
        if self.crash is not None:
            raise self.crash
        if self.refuse:
            raise SendPermitRejected('send_permit_revoked', 'test double refused the send')
        if self.returns is not _UNSET:
            return self.returns
        self.sent += 1
        return send()


class SendGuardTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.manager = EnvironmentManager(data_root=self.temp.name, event_bus=EventBus(),
            topic_bus=TopicBus(), adapter_factory=lambda mode, config: CommandAdapter())
        self.verifier = FakeVerifier()
        self.store = FakeSegmentStore()
        self.guard = RecordingGuard()
        self.facade = PluginRosFacade(plugin_id='robot', environment_manager=self.manager,
            ports=PORTS,
            bindings={'arm': {'enabled': True}, 'legacy': {'enabled': True},
                      'almost': {'enabled': True}, 'stop': {'enabled': True}},
            command_contract=CommandContractSeams(
                session_id=SESSION, verifier=self.verifier, segment_store=self.store,
                send_guard=self.guard))
        self.arm = self.facade.action_client('arm')
        self.legacy = self.facade.action_client('legacy')
        self.almost = self.facade.action_client('almost')
        self.stop = self.facade.service_client('stop')
        finish(self.manager, 'ros2')
        self.manager.runtime_running = lambda: True
        self.uuid_patch = patch('astrbot_ex.core.environments.ros2.interfaces.goal_uuid_message',
                                side_effect=lambda value: FakeGoalUUID(value))
        self.uuid_patch.start()

    def tearDown(self):
        self.uuid_patch.stop()
        self.manager.runtime_running = lambda: False
        self.facade.close()
        self.manager.close()
        self.temp.cleanup()

    # -- helpers -----------------------------------------------------------
    def wire(self, *, verifier=_UNSET, store=_UNSET, guard=_UNSET, session_id=SESSION):
        self.facade.command_contract = CommandContractSeams(
            session_id=session_id,
            verifier=self.verifier if verifier is _UNSET else verifier,
            segment_store=self.store if store is _UNSET else store,
            send_guard=self.guard if guard is _UNSET else guard)

    def issue(self, *, parent_command_id='cmd-1', facade_owner_id=None,
              environment_generation=None, binding_generation=None,
              session_id=SESSION, expires_monotonic_ns=None,
              resources=('fixture_arm.arm_base',)):
        port = self.arm._port
        return _issue_for_framework(
            parent_command_id=parent_command_id,
            owner_id=self.facade.owner_id,
            generation=port.generation,
            facade_owner_id=self.facade.owner_id if facade_owner_id is None else facade_owner_id,
            port_id=port.declaration['id'],
            endpoint_topic=port.resolved_topic or port.binding['topic'],
            interface_type=port.binding['message_type'],
            environment_generation=(port.generation if environment_generation is None
                                    else environment_generation),
            binding_generation=(port.binding_generation if binding_generation is None
                                else binding_generation),
            resources=resources,
            expires_monotonic_ns=(time.monotonic_ns() + 10 ** 9
                                  if expires_monotonic_ns is None else expires_monotonic_ns),
            session_id=session_id, task_id="task-1")

    def request(self, *, authorization=_UNSET, segment_id='seg-1',
                parent_command_id='cmd-1', goal=_UNSET, deadline_ns=None):
        if authorization is _UNSET:
            authorization = self.issue(parent_command_id=parent_command_id)
        if goal is _UNSET:
            goal = self.arm.new_goal()
        deadline = Deadline(
            monotonic_ns=(time.monotonic_ns() + 10 ** 9 if deadline_ns is None else deadline_ns),
            session_id=SESSION)
        return ControlledGoalRequest(authorization, segment_id, goal, deadline)

    def assert_no_native_send(self, port):
        self.assertEqual(port.native.sent, [])
        self.assertEqual(port.stats['tx_published'], 0)

    # -- 1. the legacy entry is closed on a controlled port ----------------
    def test_controlled_port_refuses_the_legacy_send_goal_entry(self):
        port = self.arm._port
        original = port._admit_operation

        def poisoned(*args, **kwargs):
            self.fail('a controlled port must refuse before _admit_operation runs')

        port._admit_operation = poisoned
        try:
            result = self.arm.send_goal(self.arm.new_goal())
        finally:
            port._admit_operation = original
        self.assertIsInstance(result, RosPublishResult)
        self.assertEqual(result.status, 'rejected')
        self.assertEqual(result.message, 'controlled_port_requires_controlled_goal')
        self.assertFalse(result.accepted)
        self.assertEqual(port.stats['rejected'], 1)
        self.assertEqual(port.stats['tx_queued'], 0)
        self.assertEqual(len(port.queue), 0)
        self.assertEqual(len(port.operations), 0)
        port.flush_one()
        self.assert_no_native_send(port)
        self.assertEqual(self.guard.calls, [])

    def test_uncontrolled_action_port_keeps_the_legacy_entry(self):
        port = self.legacy._port
        op = self.legacy.send_goal(self.legacy.new_goal())
        self.assertEqual(op.snapshot()['state'], 'queued')
        self.assertIsNone(op.contract)
        self.assertIsNone(op.authorization)
        self.assertEqual(port.stats['tx_queued'], 1)
        port.flush_one()
        self.assertEqual(len(port.native.sent), 1)
        self.assertEqual(op.snapshot()['state'], 'submitted')
        self.assertIsNone(op.snapshot()['reason'])
        # The legacy lane never consults the controlled send guard.
        self.assertEqual(self.guard.calls, [])

    def test_explicitly_disabled_controlled_policy_keeps_the_legacy_entry(self):
        port = self.almost._port
        self.assertFalse(port.declaration['controlled']['enabled'])
        op = self.almost.send_goal(self.almost.new_goal())
        self.assertEqual(op.snapshot()['state'], 'queued')
        port.flush_one()
        self.assertEqual(len(port.native.sent), 1)
        self.assertEqual(op.snapshot()['state'], 'submitted')

    def test_uncontrolled_service_port_keeps_the_legacy_call_entry(self):
        port = self.stop._port
        op = self.stop.call(self.stop.new_request())
        self.assertEqual(op.snapshot()['state'], 'queued')
        self.assertIsNone(op.contract)
        port.flush_one()
        self.assertEqual(len(port.native.sent), 1)
        self.assertEqual(op.snapshot()['state'], 'submitted')

    # -- 2. the guard owns the send ---------------------------------------
    def test_unwired_send_guard_never_reaches_the_native_endpoint(self):
        self.wire(guard=None)
        ref = self.arm.send_controlled_goal(self.request())
        port = self.arm._port
        port.flush_one()
        self.assertIs(port.server_ready, True)  # readiness ran before the guard
        self.assert_no_native_send(port)
        self.assertEqual(ref.snapshot()['state'], 'rejected')
        self.assertEqual(ref.operation.reason, 'send_permit_unwired')
        self.assertGreaterEqual(port.stats['rejected'], 1)

    def test_refusing_guard_never_reaches_the_native_endpoint(self):
        guard = RecordingGuard(refuse=True)
        self.wire(guard=guard)
        ref = self.arm.send_controlled_goal(self.request())
        port = self.arm._port
        port.flush_one()
        self.assert_no_native_send(port)
        self.assertEqual(len(guard.calls), 1)
        self.assertEqual(guard.sent, 0)
        self.assertEqual(ref.snapshot()['state'], 'rejected')
        self.assertEqual(ref.operation.reason, 'send_permit_revoked')
        self.assertGreaterEqual(port.stats['rejected'], 1)

    def test_a_guard_crash_is_unknown_and_never_a_silent_rejection(self):
        self.wire(guard=RecordingGuard(crash=RuntimeError('ledger read failed')))
        ref = self.arm.send_controlled_goal(self.request())
        port = self.arm._port
        port.flush_one()
        self.assert_no_native_send(port)
        self.assertEqual(ref.snapshot()['state'], 'unknown')
        self.assertEqual(ref.operation.reason, 'send_failed: ledger read failed')
        self.assertEqual(port.stats['error_count'], 1)

    def test_a_refusal_raised_after_the_callback_entered_is_unknown_not_rejected(self):
        # The guard's own protocol says it raises before calling ``send``. A guard
        # that calls ``send`` first and raises afterwards has still entered the
        # native write, so the outcome is ambiguous. Trusting the exception *type*
        # would report a confirmed refusal, drop the unknown barrier, and let the
        # caller retry a goal that may already be on the wire.
        class LateRefusal:
            def execute_send(self, facts, send):
                send()
                raise SendPermitRejected('send_permit_revoked',
                                         'refusal fabricated after submission')

        self.wire(guard=LateRefusal())
        ref = self.arm.send_controlled_goal(self.request())
        port = self.arm._port
        port.flush_one()
        self.assertEqual(len(port.native.sent), 1)
        self.assertEqual(ref.snapshot()['state'], 'unknown')
        self.assertEqual(ref.operation.reason, 'send_permit_revoked_after_submission')
        self.assertEqual(port.stats['error_count'], 1)
        self.assertEqual(port.stats['rejected'], 0)
        # Ambiguous writes stay registered and keep blocking the binding.
        self.assertIn(ref.operation.operation_id, port.operations)
        port.flush_one()
        self.assertEqual(len(port.native.sent), 1)

    def test_a_native_refusal_type_raised_after_the_write_is_unknown(self):
        # Same hazard from the other direction: the native call raises a type the
        # client classifies as "guard refused", but the write was already entered.
        port = self.arm._port
        original = port.native.send_goal_async

        def send_then_raise(*args, **kwargs):
            original(*args, **kwargs)
            raise SendPermitRejected('send_permit_revoked',
                                     'native submission may have happened')

        port.native.send_goal_async = send_then_raise
        ref = self.arm.send_controlled_goal(self.request())
        port.flush_one()
        self.assertEqual(len(port.native.sent), 1)
        self.assertEqual(ref.snapshot()['state'], 'unknown')
        self.assertEqual(ref.operation.reason, 'send_permit_revoked_after_submission')
        self.assertEqual(port.stats['error_count'], 1)
        self.assertEqual(port.stats['rejected'], 0)
        self.assertIn(ref.operation.operation_id, port.operations)

    def _assert_malformed_guard(self, bogus):
        guard = RecordingGuard(returns=bogus)
        self.wire(guard=guard)
        ref = self.arm.send_controlled_goal(self.request())
        port = self.arm._port
        port.flush_one()
        self.assert_no_native_send(port)
        self.assertEqual(guard.sent, 0)
        self.assertNotIn(ref.snapshot()['state'], ('submitted', 'accepted'))
        self.assertTrue(str(ref.operation.reason).startswith('send_failed'))
        self.assertEqual(ref.snapshot()['state'], 'unknown')
        # Every variant has its own real fixture. Clearing port.operations cannot
        # and must not erase manager-owned unknown-motion history.

    def test_true_is_not_a_send_future(self): self._assert_malformed_guard(True)
    def test_false_is_not_a_send_future(self): self._assert_malformed_guard(False)
    def test_verification_decision_is_not_a_send_future(self):
        self._assert_malformed_guard(VerificationDecision(verified=False))
    def test_namespace_is_not_a_send_future(self): self._assert_malformed_guard(SimpleNamespace())

    def test_verified_send_happens_exactly_once_with_the_derived_goal_id(self):
        ref = self.arm.send_controlled_goal(
            self.request(parent_command_id='parent-9', segment_id='seg-7'))
        port = self.arm._port
        self.assertEqual(len(port.operations), 1)
        self.assertIs(ref.operation, next(iter(port.operations.values())))
        self.assertIsNotNone(ref.operation.authorization)
        self.assert_no_native_send(port)
        port.flush_one()
        self.assertEqual(len(port.native.sent), 1)  # exactly one send_goal_async
        item = port.native.sent[0]
        expected = derive_goal_id('parent-9', 'seg-7')
        self.assertEqual(ref.goal_id, expected)
        self.assertEqual(bytes(item.goal_id.uuid).hex(), expected)
        self.assertEqual(port.stats['tx_published'], 1)
        self.assertEqual(ref.snapshot()['state'], 'submitted')
        self.assertEqual(self.guard.sent, 1)
        # A second flush must not resend a submitted goal.
        port.flush_one()
        self.assertEqual(len(port.native.sent), 1)
        self.assertEqual(port.stats['tx_published'], 1)

    def test_the_guard_receives_the_frozen_send_facts(self):
        ref = self.arm.send_controlled_goal(
            self.request(parent_command_id='cmd-9', segment_id='seg-9'))
        port = self.arm._port
        port.flush_one()
        self.assertEqual(len(self.guard.calls), 1)
        facts = self.guard.calls[0]
        self.assertIsInstance(facts, ControlledSendFacts)
        self.assertIs(facts.authorization, ref.operation.authorization)
        self.assertEqual(facts.port_id, 'arm')
        self.assertEqual(facts.facade_owner_id, self.facade.owner_id)
        self.assertEqual(facts.endpoint_topic, port.resolved_topic or port.binding['topic'])
        self.assertEqual(facts.interface_type, port.binding['message_type'])
        self.assertEqual(facts.environment_generation, port.generation)
        self.assertEqual(facts.binding_generation, port.binding_generation)
        record = ref.operation.contract
        self.assertEqual(facts.deadline_monotonic_ns, record.deadline_monotonic_ns)
        self.assertEqual(facts.deadline_session_id, record.deadline_session_id)

    def test_a_guarded_send_still_reaches_goal_done(self):
        ref = self.arm.send_controlled_goal(self.request(segment_id='seg-accepted'))
        port = self.arm._port
        port.flush_one()
        item = port.native.sent[0]
        item.future.set_result(NativeGoal(item.goal_id))
        self.assertEqual(ref.snapshot()['state'], 'accepted')
        self.assertTrue(ref.accepted_by_server)
        self.assertEqual(ref.snapshot()['server_reply'], 'accepted')

    # -- 3. deterministic revocation races (no sleeps) ---------------------
    def test_readiness_revocation_race_leaves_zero_sends(self):
        ref = self.arm.send_controlled_goal(self.request(segment_id='seg-race'))
        port = self.arm._port
        native = port.native
        original = native.server_is_ready

        def ready_then_revoke():
            # Returning True from readiness is the last moment the gate can change
            # before the guard; the swap is synchronous, so the race is deterministic.
            self.wire(guard=RecordingGuard(refuse=True))
            return True

        native.server_is_ready = ready_then_revoke
        try:
            port.flush_one()
        finally:
            native.server_is_ready = original
        self.assertIs(port.server_ready, True)
        self.assert_no_native_send(port)
        self.assertEqual(ref.snapshot()['state'], 'rejected')
        self.assertEqual(ref.operation.reason, 'send_permit_revoked')

    def test_revocation_between_queueing_and_flush_leaves_zero_sends(self):
        ref = self.arm.send_controlled_goal(self.request(segment_id='seg-revoked'))
        port = self.arm._port
        refusing = RecordingGuard(refuse=True)
        self.wire(guard=refusing)
        port.flush_one()
        self.assert_no_native_send(port)
        self.assertEqual(len(refusing.calls), 1)
        self.assertEqual(refusing.sent, 0)
        self.assertEqual(ref.snapshot()['state'], 'rejected')
        self.assertEqual(ref.operation.reason, 'send_permit_revoked')

    def test_rebind_before_flush_leaves_zero_sends(self):
        ref = self.arm.send_controlled_goal(self.request(segment_id='seg-rebind'))
        port = self.arm._port
        generation = port.binding_generation
        port.unavailable()
        self.assertEqual(port.binding_generation, generation + 1)
        self.assertEqual(ref.snapshot()['state'], 'expired')
        self.assertEqual(ref.operation.reason, 'binding_revoked_before_submission')
        # Even after the port is attached again, the old request is never replayed.
        self.manager.attach_port(port)
        self.assertIsNotNone(port.native)
        port.flush_one()
        self.assert_no_native_send(port)
        self.assertEqual(self.guard.calls, [])

    # -- 4. the cancel path does not depend on a new send permit -----------
    def test_cancel_after_a_guarded_send_tracks_the_same_goal(self):
        ref = self.arm.send_controlled_goal(self.request(segment_id='seg-cancel'))
        port = self.arm._port
        port.flush_one()
        item = port.native.sent[0]
        handle = NativeGoal(item.goal_id)
        item.future.set_result(handle)
        self.assertEqual(ref.snapshot()['state'], 'accepted')
        # Revoking the send permit afterwards must not remove the original goal id
        # or block cancelling the goal that was already sent.
        self.wire(guard=RecordingGuard(refuse=True))
        self.assertEqual(ref.cancel().status, 'queued')
        port.flush_one()
        self.assertEqual(handle.cancel_calls, 1)
        self.assertEqual(len(port.native.sent), 1)  # no resend
        handle.cancel_future.set_result(SimpleNamespace(
            return_code=0, goals_canceling=[SimpleNamespace(goal_id=handle.goal_id)]))
        self.assertEqual(ref.snapshot()['cancel_state'], 'accepted')
        self.assertEqual(bytes(handle.goal_id.uuid).hex(), ref.goal_id)


if __name__ == '__main__':
    unittest.main()
