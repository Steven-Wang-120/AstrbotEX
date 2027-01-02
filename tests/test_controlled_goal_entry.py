"""B03 controlled-goal entry: every refusal happens before the native endpoint.

The entry under test is ``RosActionClientHandle.send_controlled_goal``. Every refusal
must be a ``CommandContractError`` raised before anything reaches the native endpoint,
before the queue counters move and before an operation is recorded. The legacy
``send_goal`` lane stays as it was (step 2 closes it only for ports that declare
``controlled.enabled: true``; that rule lives in ``test_controlled_goal_send_guard``).

TEST-DOUBLE ONLY: the accepted paths below are wired with a fake authorization
verifier, an in-memory segment-intent store and a pass-through send guard. Nothing here
proves that a real parent authorization was issued, persisted or verified.
``accepted_by_server`` becomes true only after an explicit server acceptance,
``physical_stop_confirmed`` is always False, and a recorded segment intent is not a
deduplication or recovery claim.
"""
from __future__ import annotations
from tests.segment_test_helpers import completed

import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from astrbot_ex.core.environments.command_contract import (
    PAYLOAD_HASH_SCHEME,
    CommandContractError,
    CommandContractSeams,
    ControlledGoalRef,
    ControlledGoalRequest,
    Deadline,
    ParentAuthorization,
    SegmentIntentDecision,
    VerificationDecision,
    _issue_for_framework,
    canonical_goal_payload,
    derive_goal_id,
)
from astrbot_ex.core.environments.manager import EnvironmentManager
from astrbot_ex.core.environments.plugin_api import PluginRosFacade
from astrbot_ex.core.event_bus import EventBus
from astrbot_ex.core.topic_bus import TopicBus
from tests.test_environments import finish
from tests.test_ros2_command_clients import PORTS, CommandAdapter, Goal, NativeGoal

SESSION = 'b03-test-session'
_UNSET = object()


class FakeGoalUUID:
    """Minimal goal_uuid_message stand-in: exposes ``uuid`` as a byte list."""

    def __init__(self, value):
        self.uuid = list(bytes.fromhex(value))


class FakeVerifier:
    """Test double: an AuthorizationVerifier that never touches a ledger.

    Step 2 adds the observed binding keywords; recording all of them keeps the
    contract honest about *which* binding the verifier was asked to check.
    """

    def __init__(self, verified=True, reason=''):
        self.verified = verified
        self.reason = reason
        self.calls = []

    def verify(self, authorization, *, port_id, facade_owner_id, generation,
               endpoint_topic, interface_type, binding_generation, now_monotonic_ns):
        self.calls.append({'authorization': authorization, 'port_id': port_id,
                           'facade_owner_id': facade_owner_id, 'generation': generation,
                           'endpoint_topic': endpoint_topic,
                           'interface_type': interface_type,
                           'binding_generation': binding_generation,
                           'now_monotonic_ns': now_monotonic_ns})
        return VerificationDecision(verified=self.verified, reason=self.reason)


class AllowingSendGuard:
    """Test double: a SendGuard that records its facts and then performs the send.

    Step 2 makes the guard mandatory for every controlled send, so the entry tests
    must wire one to reach the native endpoint at all. This double only proves the
    entry/queue contract; the refusal and race behaviour of the guard itself is
    covered in ``test_controlled_goal_send_guard.py`` with refusing doubles.
    """

    def __init__(self):
        self.calls = []

    def execute_send(self, facts, send):
        self.calls.append(facts)
        return send()


class FakeSegmentStore:
    """Test double: in-memory SegmentIntentStore expressing the R3 outcomes.

    ``outcome`` selects the decision returned: ``created`` is the store's honest
    happy path, ``existing``/``conflict`` are the two idempotency answers the
    contract must refuse in this step, and ``invalid`` is a malformed shape (a
    non-``SegmentIntentDecision``) the contract must also refuse.
    ``on_record`` runs while the caller still holds its original Goal, so a test can
    mutate it to prove record and queue share one owned payload (R2).
    """

    def __init__(self, outcome='created', fail=False, on_record=None):
        self.outcome = outcome
        self.fail = fail
        self.on_record = on_record
        self.records = []
        self.attempts = 0

    def record_intent(self, record):
        self.attempts += 1
        if self.fail:
            raise OSError('segment store is unavailable')
        self.records.append(record)
        if self.on_record is not None:
            self.on_record(record)
        if self.outcome == 'invalid':
            return completed(SimpleNamespace(outcome='created', record=record))
        if self.outcome == 'existing':
            return completed(SegmentIntentDecision('existing', record, reason='already recorded'))
        if self.outcome == 'conflict':
            return completed(SegmentIntentDecision('conflict', record, reason='different payload'))
        return completed(SegmentIntentDecision('created', record))


class ControlledGoalEntryTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.manager = EnvironmentManager(data_root=self.temp.name, event_bus=EventBus(),
            topic_bus=TopicBus(), adapter_factory=lambda mode, config: CommandAdapter())
        self.verifier = FakeVerifier()
        self.store = FakeSegmentStore()
        self.guard = AllowingSendGuard()
        # Wiring seams is a test-double choice; the production default refuses.
        self.facade = PluginRosFacade(plugin_id='robot', environment_manager=self.manager,
            ports=PORTS, bindings={'arm': {'enabled': True}, 'stop': {'enabled': True}},
            command_contract=CommandContractSeams(session_id=SESSION, verifier=self.verifier,
                                                  segment_store=self.store,
                                                  send_guard=self.guard))
        self.arm = self.facade.action_client('arm')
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
    def wire(self, *, verifier=_UNSET, store=_UNSET, session_id=SESSION, clock_ns=None,
             guard=_UNSET):
        self.facade.command_contract = CommandContractSeams(
            session_id=session_id,
            verifier=self.verifier if verifier is _UNSET else verifier,
            segment_store=self.store if store is _UNSET else store,
            send_guard=self.guard if guard is _UNSET else guard,
            **({'clock_ns': clock_ns} if clock_ns is not None else {}))

    def issue(self, *, parent_command_id='cmd-1', facade_owner_id=None,
              environment_generation=None, binding_generation=None,
              session_id=SESSION, expires_monotonic_ns=None, resources=('arm',)):
        port = self.arm._port
        return _issue_for_framework(
            parent_command_id=parent_command_id,
            # Step 2 keeps four identities apart: the plugin owner/generation is a
            # separate axis from the ROS facade instance and the two port generations.
            owner_id=self.facade.owner_id,
            generation=port.generation,
            facade_owner_id=(self.facade.owner_id if facade_owner_id is None
                             else facade_owner_id),
            port_id=port.declaration['id'],
            endpoint_topic=port.resolved_topic or port.binding['topic'],
            interface_type=port.binding['message_type'],
            environment_generation=(port.generation if environment_generation is None
                                    else environment_generation),
            binding_generation=(port.binding_generation if binding_generation is None
                                else binding_generation),
            resources=resources,
            expires_monotonic_ns=(time.monotonic_ns() + 10 ** 9 if expires_monotonic_ns is None
                                  else expires_monotonic_ns),
            session_id=session_id, task_id="task-1")

    def request(self, *, authorization=_UNSET, segment_id='seg-1', goal=_UNSET,
                deadline=_UNSET, parent_command_id='cmd-1', session_id=SESSION):
        if authorization is _UNSET:
            authorization = self.issue(parent_command_id=parent_command_id, session_id=session_id)
        if goal is _UNSET:
            goal = self.arm.new_goal()
        if deadline is _UNSET:
            deadline = Deadline(monotonic_ns=time.monotonic_ns() + 10 ** 9, session_id=session_id)
        return ControlledGoalRequest(authorization, segment_id, goal, deadline)

    def assert_no_side_effects(self, port):
        self.assertIsNotNone(port)
        if port.native is not None:
            self.assertEqual(port.native.sent, [])
        self.assertEqual(port.stats['tx_queued'], 0)
        self.assertEqual(port.stats['tx_published'], 0)
        self.assertEqual(len(port.operations), 0)

    def assert_rejected(self, code, request, port=None):
        port = self.arm._port if port is None else port
        with self.assertRaises(CommandContractError) as caught:
            self.arm.send_controlled_goal(request)
        self.assertEqual(caught.exception.code, code)
        self.assert_no_side_effects(port)
        return caught.exception

    def unminted_authorization(self):
        """A field-complete ParentAuthorization built without the module factory.

        Step 2 fills every field, so direct construction succeeds and only the module
        seal distinguishes it from a real authorization.
        """
        port = self.arm._port
        return ParentAuthorization(
            authorization_id='0' * 32, parent_command_id='cmd-1',
            owner_id=self.facade.owner_id, generation=port.generation,
            facade_owner_id=self.facade.owner_id, port_id=port.declaration['id'],
            endpoint_topic=port.resolved_topic or port.binding['topic'],
            interface_type=port.binding['message_type'],
            environment_generation=port.generation,
            binding_generation=port.binding_generation,
            resources=('arm',), expires_monotonic_ns=time.monotonic_ns() + 10 ** 9,
            session_id=SESSION, task_id="task-1")

    # -- request shape -----------------------------------------------------
    def test_request_must_be_a_controlled_goal_request(self):
        for bad in ({'parent_authorization': None}, None, Goal(), 'request'):
            with self.subTest(bad=type(bad).__name__):
                with self.assertRaises(CommandContractError) as caught:
                    self.arm.send_controlled_goal(bad)
                self.assertEqual(caught.exception.code, 'invalid_contract_request')
                self.assert_no_side_effects(self.arm._port)

    # -- parent authorization ---------------------------------------------
    def test_missing_parent_authorization(self):
        self.assert_rejected('missing_parent_authorization', self.request(authorization=None))

    def test_forged_parent_authorization_is_refused(self):
        for forged in ({'authorization_id': '0' * 32}, True, 'authorization', 1):
            with self.subTest(forged=type(forged).__name__):
                self.assert_rejected('invalid_parent_authorization',
                                     self.request(authorization=forged))
        self.assert_rejected('invalid_parent_authorization',
                             self.request(authorization=self.unminted_authorization()))

    def test_expired_parent_authorization(self):
        # A clock far past the minted expiry proves the expiry check, without a
        # factory that accepts a past expires_monotonic_ns.
        self.wire(clock_ns=lambda: time.monotonic_ns() + 10 ** 12)
        self.assert_rejected('authorization_expired', self.request())

    def test_parent_authorization_session_mismatch(self):
        self.assert_rejected('session_mismatch', self.request(authorization=self.issue(session_id='other')))

    def test_parent_authorization_owner_mismatch(self):
        # Step 2: step 10 compares the ROS facade instance, never the plugin owner.
        # ``facade_owner_id`` is the facade's random id and must not stand in for an
        # OwnerBinding, so a different facade is a scope mismatch.
        self.assert_rejected('authorization_scope_mismatch',
                             self.request(authorization=self.issue(
                                 facade_owner_id='0' * 32)))

    def test_parent_authorization_generation_mismatch(self):
        # Step 2: the generation compared here is the *environment* generation.
        self.assert_rejected('authorization_scope_mismatch',
                             self.request(authorization=self.issue(
                                 environment_generation=self.arm._port.generation + 1)))

    def test_a_plugin_owner_never_impersonates_the_facade(self):
        # Passing the plugin owner as the facade is exactly the confusion step 10
        # refuses to make: the two identities are checked on separate axes.
        self.assert_rejected('authorization_scope_mismatch',
                             self.request(authorization=self.issue(
                                 facade_owner_id=self.arm._port.declaration['id'])))

    def test_the_plugin_owner_axis_is_left_to_the_verifier(self):
        # Step 10 must not re-use the facade check for the plugin owner: an
        # authorization minted for another plugin owner passes the facade scope check
        # and is *only* refused by a verifier that consults the real registry.
        other_owner = 'f' * 32
        authorization = _issue_for_framework(
            parent_command_id='cmd-1', owner_id=other_owner,
            generation=self.arm._port.generation, facade_owner_id=self.facade.owner_id,
            port_id='arm',
            endpoint_topic=self.arm._port.resolved_topic or self.arm._port.binding['topic'],
            interface_type=self.arm._port.binding['message_type'],
            environment_generation=self.arm._port.generation,
            binding_generation=self.arm._port.binding_generation,
            resources=('arm',),
            expires_monotonic_ns=time.monotonic_ns() + 10 ** 9, session_id=SESSION, task_id="task-1")
        ref = self.arm.send_controlled_goal(self.request(authorization=authorization))
        self.assertEqual(ref.state, 'queued')
        self.assertEqual(ref.operation.contract.owner_id, other_owner)
        # The recorded owner is the authorization's, not the facade's.
        self.assertNotEqual(ref.operation.contract.owner_id, self.facade.owner_id)

    # -- segment identity --------------------------------------------------
    def test_missing_segment_id(self):
        self.assert_rejected('missing_segment_id', self.request(segment_id=None))

    def test_invalid_segment_id(self):
        for segment in (123, b'seg-1', '', 'seg/1', 'seg#1', '-leading', 'a' * 65):
            with self.subTest(segment=segment):
                with self.assertRaises(CommandContractError) as caught:
                    self.arm.send_controlled_goal(self.request(segment_id=segment))
                # The contract groups "absent" and "malformed" under two codes;
                # an empty string is the one boundary either side may claim.
                allowed = ('invalid_segment_id', 'missing_segment_id') if segment == '' else ('invalid_segment_id',)
                self.assertIn(caught.exception.code, allowed)
                self.assert_no_side_effects(self.arm._port)

    # -- goal payload ------------------------------------------------------
    def test_missing_goal(self):
        self.assert_rejected('missing_goal', self.request(goal=None))

    def test_wrong_goal_type(self):
        for bad in (object(), 'goal', {'positions': [0.1]}, [0.1, 0.2, 0.3]):
            with self.subTest(bad=type(bad).__name__):
                self.assert_rejected('invalid_goal_type', self.request(goal=bad))

    # -- deadline ----------------------------------------------------------
    def test_missing_deadline(self):
        self.assert_rejected('missing_deadline', self.request(deadline=None))

    def test_non_finite_deadline(self):
        for value in (True, False, 1.5, '100'):
            with self.subTest(value=value):
                with self.assertRaises(CommandContractError) as caught:
                    # Refusal may happen when the Deadline is built or when the
                    # contract is validated; either way it is the same code.
                    self.arm.send_controlled_goal(
                        self.request(deadline=Deadline(monotonic_ns=value, session_id=SESSION)))
                self.assertEqual(caught.exception.code, 'deadline_not_finite')
                self.assert_no_side_effects(self.arm._port)

    def test_expired_deadline(self):
        self.assert_rejected('deadline_expired', self.request(
            deadline=Deadline(monotonic_ns=time.monotonic_ns() - 1, session_id=SESSION)))

    def test_deadline_session_mismatch(self):
        self.assert_rejected('deadline_session_mismatch', self.request(
            deadline=Deadline(monotonic_ns=time.monotonic_ns() + 10 ** 9, session_id='other')))

    # -- seams -------------------------------------------------------------
    def test_verifier_unwired(self):
        self.wire(verifier=None, store=self.store)
        self.assert_rejected('authorization_verifier_unwired', self.request())

    def test_verifier_rejects(self):
        verifier = FakeVerifier(verified=False, reason='parent authorization revoked')
        self.wire(verifier=verifier)
        self.assert_rejected('authorization_not_verified', self.request())
        self.assertEqual(len(verifier.calls), 1)

    def test_segment_store_unwired(self):
        self.wire(verifier=self.verifier, store=None)
        self.assert_rejected('segment_store_unwired', self.request())

    def test_segment_store_failure_is_never_sent(self):
        store = FakeSegmentStore(fail=True)
        self.wire(verifier=self.verifier, store=store)
        self.assert_rejected('segment_store_write_failed', self.request())
        self.assertEqual(store.attempts, 1)
        self.assertEqual(store.records, [])

    def test_default_seams_refuse_every_controlled_goal(self):
        default = PluginRosFacade(plugin_id='default').command_contract
        self.assertIsInstance(default, CommandContractSeams)
        self.assertIsNone(default.session_id)
        self.assertIsNone(default.verifier)
        self.assertIsNone(default.segment_store)
        self.assertIsNone(default.send_guard)
        self.facade.command_contract = CommandContractSeams()
        with self.assertRaises(CommandContractError) as caught:
            self.arm.send_controlled_goal(self.request())
        self.assertIn(caught.exception.code,
                      ('session_mismatch', 'deadline_session_mismatch'))
        self.assert_no_side_effects(self.arm._port)

    # -- step 2: the send guard is a mandatory seam ------------------------
    def test_unwired_send_guard_refuses_at_send_time_not_at_enqueue(self):
        # Validation, verification and the segment record all still pass; only the
        # transmission is refused, and it is refused before any native call.
        self.wire(guard=None)
        ref = self.arm.send_controlled_goal(self.request(segment_id='seg-no-guard'))
        port = self.arm._port
        self.assertEqual(ref.snapshot()['state'], 'queued')
        self.assertEqual(len(self.store.records), 1)
        port.flush_one()
        self.assertEqual(ref.snapshot()['state'], 'rejected')
        self.assertEqual(ref.operation.reason, 'send_permit_unwired')
        self.assertEqual(port.native.sent, [])
        self.assertEqual(port.stats['tx_published'], 0)

    def test_the_operation_carries_the_validated_authorization_object(self):
        authorization = self.issue(parent_command_id='cmd-auth')
        ref = self.arm.send_controlled_goal(self.request(authorization=authorization))
        self.assertIs(ref.operation.authorization, authorization)
        self.assertIsNotNone(ref.operation.contract)
        self.assertEqual(ref.operation.contract.parent_command_id, 'cmd-auth')

    # -- R3: idempotency answers must refuse, never double-queue ------------
    def test_existing_segment_is_refused_not_queued(self):
        self.store.outcome = 'existing'
        error = self.assert_rejected('segment_reference_unavailable', self.request())
        self.assertEqual(self.store.attempts, 1)
        self.assertEqual(len(self.store.records), 1)
        self.assertIn(self.store.records[0].goal_id, error.detail)

    def test_conflicting_segment_identity_is_refused(self):
        self.store.outcome = 'conflict'
        self.assert_rejected('segment_identity_conflict', self.request())
        self.assertEqual(len(self.store.records), 1)

    def test_malformed_store_decision_is_refused(self):
        self.store.outcome = 'invalid'
        self.assert_rejected('segment_store_invalid_decision', self.request())
        self.assertEqual(len(self.store.records), 1)

    # -- port state --------------------------------------------------------
    def test_unbound_port_refuses_before_validation(self):
        # A manager that never switched to ros2: the endpoint is never attached.
        temp = tempfile.TemporaryDirectory()
        manager = EnvironmentManager(data_root=temp.name, event_bus=EventBus(),
            topic_bus=TopicBus(), adapter_factory=lambda mode, config: CommandAdapter())
        facade = PluginRosFacade(plugin_id='unbound', environment_manager=manager,
            ports=PORTS, bindings={'arm': {'enabled': True}},
            command_contract=CommandContractSeams(session_id=SESSION, verifier=self.verifier,
                                                  segment_store=self.store))
        try:
            handle = facade.action_client('arm')
            port = handle._port
            self.assertIsNone(port.native)
            with self.assertRaises(CommandContractError) as caught:
                handle.send_controlled_goal(ControlledGoalRequest(None, None, None, None))
            self.assertEqual(caught.exception.code, 'port_not_bound')
            self.assert_no_side_effects(port)
        finally:
            facade.close()
            manager.close()
            temp.cleanup()

    def test_service_port_refuses_a_controlled_goal(self):
        port = self.stop._port
        with self.assertRaises(CommandContractError) as caught:
            self.stop._port.submit_controlled(ControlledGoalRequest(None, None, None, None))
        self.assertEqual(caught.exception.code, 'invalid_port_direction')
        self.assert_no_side_effects(port)

    # -- R2: one owned copy feeds both the record and the queue ------------
    def test_record_and_queue_use_one_owned_copy(self):
        port = self.arm._port
        original = self.arm.new_goal()
        self.assertEqual(original.positions, [0.1, 0.2, 0.3])

        def mutate_while_recording(record):
            # The store runs while the caller still holds its own goal object.
            original.positions[0] = 999.0

        self.store.on_record = mutate_while_recording
        ref = self.arm.send_controlled_goal(self.request(goal=original, segment_id='seg-owned'))
        record = self.store.records[0]
        self.assertEqual(original.positions[0], 999.0)  # the caller's object was changed
        self.assertEqual(record.payload_hash_scheme, PAYLOAD_HASH_SCHEME)
        self.assertEqual(record.payload_hash_scheme, 'canonical-json-v1')
        self.assertEqual(port.stats['tx_queued'], 1)
        port.flush_one()
        self.assertEqual(len(port.native.sent), 1)
        queued = port.native.sent[0].request
        self.assertIsNot(queued, original)
        self.assertEqual(queued.positions, [0.1, 0.2, 0.3])
        # Recomputing the digest over the actually queued copy reproduces the record.
        _, digest = canonical_goal_payload(queued, Goal)
        self.assertEqual(digest, record.payload_hash)
        self.assertEqual(ref.snapshot()['state'], 'submitted')

    # -- R4: a ref tracks the operation instead of freezing at "queued" ---
    def test_ref_snapshot_reports_server_reply_and_delegates(self):
        port = self.arm._port

        # 1. No server reply yet: 'none', distinct from a rejection.
        ref = self.arm.send_controlled_goal(self.request(segment_id='seg-none'))
        self.assertIsInstance(ref, ControlledGoalRef)
        self.assertFalse(ref.already_recorded)
        self.assertEqual(ref.snapshot()['server_reply'], 'none')
        self.assertFalse(ref.accepted_by_server)
        self.assertIs(ref.operation, port.operations[ref.operation_id])
        self.assertIsNone(ref.result())
        self.assertIsNone(ref.take_feedback())
        canceled = ref.cancel()
        self.assertEqual(canceled.status, 'queued')
        self.assertEqual(ref.snapshot()['state'], 'canceled')
        self.assertEqual(ref.snapshot()['cancel_state'], 'accepted')
        self.assertEqual(port.stats['tx_published'], 0)

        # 2. The server explicitly rejects the goal.
        ref = self.arm.send_controlled_goal(self.request(segment_id='seg-rejected'))
        port.flush_one()
        item = port.native.sent[-1]
        item.future.set_result(NativeGoal(item.goal_id, accepted=False))
        self.assertFalse(ref.accepted_by_server)
        self.assertEqual(ref.snapshot()['server_reply'], 'rejected')
        self.assertEqual(ref.snapshot()['accepted'], False)
        self.assertEqual(ref.snapshot()['state'], 'rejected')

        # 3. The server accepts it; result, feedback and snapshot stay live.
        ref = self.arm.send_controlled_goal(self.request(segment_id='seg-accepted'))
        port.flush_one()
        item = port.native.sent[-1]
        handle = NativeGoal(item.goal_id)
        item.future.set_result(handle)
        self.assertTrue(ref.accepted_by_server)
        self.assertEqual(ref.snapshot()['server_reply'], 'accepted')
        self.assertEqual(ref.snapshot()['state'], 'accepted')
        body = SimpleNamespace(positions=[0.2, 0.3, 0.4])
        item.feedback(SimpleNamespace(feedback=body))
        self.assertIs(ref.take_feedback(), body)
        self.assertEqual(ref.snapshot()['feedback_count'], 1)
        handle.result_future.set_result(SimpleNamespace(status=4, result='moved'))
        self.assertEqual(ref.result(), 'moved')
        self.assertEqual(ref.snapshot()['result_status'], 4)
        self.assertEqual(ref.snapshot()['state'], 'succeeded')
        self.assertEqual(ref.snapshot()['server_reply'], 'accepted')

    # -- TEST-DOUBLE ONLY end-to-end --------------------------------------
    def test_controlled_goal_queues_through_the_legacy_lane(self):
        """TEST-DOUBLE ONLY: fake verifier + in-memory store, no real authorization."""
        port = self.arm._port
        request = self.request(parent_command_id='parent-1', segment_id='seg-1')
        ref = self.arm.send_controlled_goal(request)
        self.assertIsInstance(ref, ControlledGoalRef)
        self.assertEqual(ref.state, 'queued')
        self.assertEqual(ref.goal_id, derive_goal_id('parent-1', 'seg-1'))
        self.assertEqual(ref.segment_id, 'seg-1')
        self.assertEqual(ref.parent_command_id, 'parent-1')
        self.assertFalse(ref.already_recorded)
        self.assertFalse(ref.accepted_by_server)
        self.assertFalse(ref.physical_stop_confirmed)
        # Intent persisted exactly once, before any native write.
        self.assertEqual(self.store.attempts, 1)
        self.assertEqual(len(self.store.records), 1)
        record = self.store.records[0]
        self.assertIs(record, port.operations[ref.operation_id].contract)
        self.assertEqual(record.goal_id, ref.goal_id)
        self.assertEqual(record.segment_id, 'seg-1')
        self.assertEqual(record.parent_command_id, 'parent-1')
        self.assertEqual(record.port_id, 'arm')
        self.assertEqual(record.owner_id, self.facade.owner_id)
        # R6: the record carries the effective binding, not the declaration default.
        self.assertEqual(record.endpoint_topic, port.binding['topic'])
        self.assertEqual(record.interface_type, port.binding['message_type'])
        self.assertEqual(record.environment_generation, port.generation)
        self.assertEqual(record.binding_generation, port.binding_generation)
        self.assertEqual(record.goal_payload_type, f'{Goal.__module__}.{Goal.__qualname__}')
        self.assertEqual(record.payload_hash_scheme, PAYLOAD_HASH_SCHEME)
        self.assertIn('payload_hash_scheme', record.to_dict())
        self.assertEqual(ref.snapshot()['server_reply'], 'none')
        self.assertEqual(ref.snapshot()['state'], 'queued')
        self.assertFalse(ref.snapshot()['accepted_by_server'])
        self.assertFalse(ref.snapshot()['physical_stop_confirmed'])
        self.assertEqual(port.native.sent, [])
        self.assertEqual(port.stats['tx_queued'], 1)
        self.assertEqual(port.stats['tx_published'], 0)
        self.assertIs(ref.operation, port.operations[ref.operation_id])
        self.assertEqual(len(self.verifier.calls), 1)
        self.assertEqual(self.verifier.calls[0]['port_id'], 'arm')
        self.assertEqual(self.verifier.calls[0]['facade_owner_id'], self.facade.owner_id)
        self.assertEqual(self.verifier.calls[0]['generation'], port.generation)
        self.assertIsInstance(self.verifier.calls[0]['now_monotonic_ns'], int)
        # The unchanged single lane publishes the derived goal id.
        port.flush_one()
        self.assertEqual(len(port.native.sent), 1)
        self.assertEqual(bytes(port.native.sent[0].goal_id.uuid).hex(), ref.goal_id)
        self.assertEqual(port.stats['tx_published'], 1)

    # -- R6: effective binding metadata, not the port's current endpoint ---
    def test_record_keeps_the_effective_binding_and_not_the_declaration(self):
        temp = tempfile.TemporaryDirectory()
        manager = EnvironmentManager(data_root=temp.name, event_bus=EventBus(),
            topic_bus=TopicBus(), adapter_factory=lambda mode, config: CommandAdapter())
        store = FakeSegmentStore()
        bindings = {'arm': {'enabled': True, 'topic': '/b03/custom_joints',
                            'message_type': 'fixture_control/action/MoveJoints'}}
        facade = PluginRosFacade(plugin_id='robot', environment_manager=manager,
            ports=PORTS, bindings=bindings,
            command_contract=CommandContractSeams(session_id=SESSION,
                                                  verifier=self.verifier, segment_store=store))
        try:
            handle = facade.action_client('arm')
            port = handle._port
            finish(manager, 'ros2')
            manager.runtime_running = lambda: True
            self.assertNotEqual(port.binding['topic'], port.declaration['default_topic'])
            authorization = _issue_for_framework(
                parent_command_id='cmd-1', owner_id=facade.owner_id,
                generation=port.generation, facade_owner_id=facade.owner_id,
                port_id='arm',
                endpoint_topic=port.resolved_topic or port.binding['topic'],
                interface_type=port.binding['message_type'],
                environment_generation=port.generation,
                binding_generation=port.binding_generation,
                resources=('arm',),
                expires_monotonic_ns=time.monotonic_ns() + 10 ** 9,
                session_id=SESSION, task_id="task-1")
            request = ControlledGoalRequest(
                authorization, 'seg-1', handle.new_goal(),
                Deadline(monotonic_ns=time.monotonic_ns() + 10 ** 9, session_id=SESSION))
            ref = handle.send_controlled_goal(request)
            record = store.records[0]
            self.assertEqual(record.endpoint_topic, '/b03/custom_joints')
            self.assertEqual(record.interface_type, 'fixture_control/action/MoveJoints')
            self.assertEqual(record.environment_generation, port.generation)
            self.assertEqual(record.binding_generation, port.binding_generation)
            self.assertEqual(record.port_id, 'arm')
            self.assertEqual(ref.snapshot()['environment_generation'], port.generation)
            self.assertEqual(ref.snapshot()['binding_generation'], port.binding_generation)
        finally:
            facade.close()
            manager.close()
            temp.cleanup()

    # -- legacy lane unchanged --------------------------------------------
    def test_legacy_send_goal_still_queues_and_publishes(self):
        goal = self.arm.new_goal()
        op = self.arm.send_goal(goal)
        self.assertEqual(op.snapshot()['state'], 'queued')
        self.assertIsNone(op.contract)
        self.assertFalse(self.arm._port.native.sent)
        self.arm._port.flush_one()
        item = self.arm._port.native.sent[0]
        self.assertEqual(item.request.positions[0], 0.1)
        self.assertEqual(bytes(item.goal_id.uuid).hex(), op.snapshot()['goal_id'])
        self.assertTrue(op.snapshot()['submitted'])


if __name__ == '__main__':
    unittest.main()
