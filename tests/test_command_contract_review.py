"""Adversarial regressions from Codex's independent review; in-process fakes only."""
from array import array
from types import SimpleNamespace
import unittest

from astrbot_ex.core.environments import command_contract as cc
from tests import test_controlled_goal_entry as fixtures


class PayloadGoal:
    def __init__(self, payload):
        self.payload = payload


class ChangingCopyGoal(fixtures.Goal):
    def __deepcopy__(self, memo):
        owned = type(self)()
        owned.positions = [value + 1 for value in self.positions]
        return owned


class CanonicalPayloadReviewTest(unittest.TestCase):
    def test_bytes_cannot_collide_with_a_literal_mapping(self):
        _, bytes_hash = cc.canonical_goal_payload(PayloadGoal(b'a'), PayloadGoal)
        _, mapping_hash = cc.canonical_goal_payload(PayloadGoal({'$bytes': '61'}), PayloadGoal)
        self.assertNotEqual(bytes_hash, mapping_hash)

    def test_mapping_goal_contents_are_not_hidden_by_object_attributes(self):
        class MappingGoal(dict):
            pass

        first, second = MappingGoal(target=1), MappingGoal(target=2)
        first.note = second.note = 'same metadata'
        self.assertNotEqual(cc.canonical_goal_payload(first, MappingGoal)[1],
                            cc.canonical_goal_payload(second, MappingGoal)[1])

    def test_message_slots_do_not_hide_inherited_instance_fields(self):
        class MixedGoal(fixtures.Goal):
            __slots__ = ('duration',)

        first, second = MixedGoal(), MixedGoal()
        first.duration = second.duration = 100
        second.positions[0] = 9.0
        self.assertNotEqual(cc.canonical_goal_payload(first, MixedGoal)[1],
                            cc.canonical_goal_payload(second, MixedGoal)[1])

    def test_mapping_cannot_impersonate_a_nested_message(self):
        nested = PayloadGoal(1)
        impersonation = {'__type__': f'{PayloadGoal.__module__}.{PayloadGoal.__qualname__}',
                         'fields': {'payload': 1}}
        self.assertNotEqual(cc.canonical_goal_payload(PayloadGoal(nested), PayloadGoal)[1],
                            cc.canonical_goal_payload(PayloadGoal(impersonation), PayloadGoal)[1])

    def test_ros_primitive_array_values_have_a_reproducible_hash(self):
        first = PayloadGoal(array('d', [0.1, 0.2]))
        second = PayloadGoal(array('d', [0.1, 0.2]))
        try:
            first_hash = cc.canonical_goal_payload(first, PayloadGoal)[1]
            second_hash = cc.canonical_goal_payload(second, PayloadGoal)[1]
        except cc.CommandContractError as exc:
            self.fail(f'a supported primitive array was rejected: {exc}')
        self.assertEqual(first_hash, second_hash)
        second.payload[1] = 0.3
        self.assertNotEqual(first_hash, cc.canonical_goal_payload(second, PayloadGoal)[1])

    def test_invalid_unicode_is_a_contract_error(self):
        try:
            cc.canonical_goal_payload(PayloadGoal('\ud800'), PayloadGoal)
        except Exception as exc:
            self.assertIsInstance(exc, cc.CommandContractError)
            self.assertEqual(exc.code, 'goal_not_serializable')
        else:
            self.fail('an invalid UTF-8 payload was accepted')

    def test_unreadable_message_metadata_is_a_contract_error(self):
        class BrokenMetadataGoal:
            @property
            def get_fields_and_field_types(self):
                raise RuntimeError('metadata unavailable')

        try:
            cc.canonical_goal_payload(BrokenMetadataGoal(), BrokenMetadataGoal)
        except Exception as exc:
            self.assertIsInstance(exc, cc.CommandContractError)
            self.assertEqual(exc.code, 'goal_not_serializable')
        else:
            self.fail('unreadable message metadata was accepted')


class ControlledEntryReviewTest(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.ControlledGoalEntryTest()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)

    def test_record_hash_matches_the_actual_single_copy_sent(self):
        fixture = self.fixture
        fixture.arm.send_controlled_goal(fixture.request(goal=ChangingCopyGoal()))
        fixture.arm._port.flush_one()
        sent = fixture.arm._port.native.sent[0].request
        self.assertEqual(fixture.store.records[0].payload_hash,
                         cc.canonical_goal_payload(sent, fixtures.Goal)[1])

    def test_terminal_done_is_preserved_from_the_actual_operation(self):
        fixture = self.fixture
        ref = fixture.arm.send_controlled_goal(fixture.request())
        fixture.arm._port.flush_one()
        item = fixture.arm._port.native.sent[0]
        handle = fixtures.NativeGoal(item.goal_id)
        item.future.set_result(handle)
        handle.result_future.set_result(SimpleNamespace(status=4, result='complete'))
        self.assertIs(ref.operation.snapshot()['done'], True)
        self.assertIs(ref.snapshot()['done'], True)

    def test_missing_goal_class_is_a_contract_error_without_submission(self):
        fixture = self.fixture
        request = fixture.request()
        fixture.arm._port.message_type = SimpleNamespace()
        try:
            fixture.arm.send_controlled_goal(request)
        except Exception as exc:
            self.assertIsInstance(exc, cc.CommandContractError)
            self.assertEqual(exc.code, 'goal_type_unavailable')
        else:
            self.fail('a missing Goal class was accepted')
        self.assertEqual(fixture.arm._port.native.sent, [])
        self.assertEqual(fixture.arm._port.stats['tx_queued'], 0)
        self.assertEqual(fixture.store.records, [])

    def test_relative_endpoint_is_recorded_as_its_resolved_absolute_name(self):
        fixture = self.fixture
        fixture.arm._port.binding['topic'] = 'move'
        fixture.arm._port.resolved_topic = '/robot-one/move'
        fixture.arm.send_controlled_goal(fixture.request())
        self.assertEqual(fixture.store.records[0].endpoint_topic, '/robot-one/move')

    def test_resolved_remapping_takes_precedence_over_absolute_configuration(self):
        fixture = self.fixture
        fixture.arm._port.binding['topic'] = '/original/move'
        fixture.arm._port.resolved_topic = '/remapped/move'
        fixture.arm.send_controlled_goal(fixture.request())
        self.assertEqual(fixture.store.records[0].endpoint_topic, '/remapped/move')

    def test_unresolved_relative_endpoint_is_refused_before_recording(self):
        fixture = self.fixture
        fixture.arm._port.binding['topic'] = 'move'
        fixture.arm._port.resolved_topic = None
        with self.assertRaises(cc.CommandContractError) as caught:
            fixture.arm.send_controlled_goal(fixture.request())
        self.assertEqual(caught.exception.code, 'port_not_bound')
        self.assertEqual(fixture.store.records, [])
        self.assertEqual(fixture.arm._port.stats['tx_queued'], 0)
        self.assertEqual(fixture.arm._port.native.sent, [])


class SnapshotReviewTest(unittest.TestCase):
    def test_snapshot_failure_is_not_reported_as_a_queued_operation(self):
        class BrokenOperation:
            def snapshot(self):
                raise RuntimeError('operation snapshot unavailable')

        ref = cc.ControlledGoalRef('operation', 'a' * 32, 'segment', 'parent',
                                   operation=BrokenOperation())
        with self.assertRaisesRegex(RuntimeError, 'snapshot unavailable'):
            ref.snapshot()

    def test_reference_uses_one_coherent_operation_snapshot(self):
        class RacingOperation:
            accepted = True
            state = 'succeeded'
            done = True

            def snapshot(self):
                snapshot = {'accepted': self.accepted, 'state': self.state, 'done': self.done}
                # Simulate a callback after the operation snapshot releases its lock.
                self.accepted, self.state, self.done = False, 'unknown', False
                return snapshot

        ref = cc.ControlledGoalRef('operation', 'a' * 32, 'segment', 'parent',
                                   operation=RacingOperation())
        snapshot = ref.snapshot()
        self.assertEqual(snapshot['state'], 'succeeded')
        self.assertIs(snapshot['done'], True)
        self.assertEqual(snapshot['server_reply'], 'accepted')
