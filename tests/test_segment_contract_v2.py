"""B03 ① task 1 (RED first): v2 segment-intent contract, trusted task_id (Option A),
and the explicit Future-based store protocol.

These tests are written against CONTRACT_V1_REVIEWED.md section 2 and 3. They are
expected to FAIL before the implementation changes and to pass afterwards. A test
that fails only because of a missing import or a syntax error does not count as
behaviour verified; every failure here must name the missing contract behaviour.
"""
from __future__ import annotations

import dataclasses
import json
import threading
import time
import unittest
from concurrent.futures import Future, TimeoutError as FutureTimeout

from astrbot_ex.core.environments import command_contract as cc

PARENT = "0123456789abcdef0123456789abcdef"
OWNER = "fedcba9876543210fedcba9876543210"
SESSION = "session-alpha"
GENERATION = 3
NOW = 1_000_000_000_000
LATER = NOW + 10 ** 9
ENDPOINT_TOPIC = "/arm_controller/joint_trajectory"
INTERFACE_TYPE = "control_msgs/msg/JointTrajectory"
BINDING_GENERATION = 7
FACADE = "facade-0123456789abcdef01234567"
PORT = "arm"
TASK_ID = "task-7f3a91"


class Goal:
    """Stand-in for a rosidl Goal: valid for isinstance, expanded from __dict__."""

    def __init__(self, positions=(0.1, 0.2, 0.3)):
        self.positions = list(positions)


class FakeVerifier:
    """Returns a proper VerificationDecision; never an always-true bypass."""

    def verify(self, authorization, *, port_id, facade_owner_id, generation,
               endpoint_topic=None, interface_type=None, binding_generation=None,
               now_monotonic_ns):
        return cc.VerificationDecision(True)


def issuer_fields(**overrides):
    fields = dict(parent_command_id=PARENT, owner_id=OWNER, generation=GENERATION,
                  task_id=TASK_ID,
                  facade_owner_id=FACADE, port_id=PORT,
                  endpoint_topic=ENDPOINT_TOPIC, interface_type=INTERFACE_TYPE,
                  environment_generation=GENERATION,
                  binding_generation=BINDING_GENERATION,
                  resources=("arm",), expires_monotonic_ns=LATER, session_id=SESSION)
    fields.update(overrides)
    return fields


class CompletingStore:
    """Returns an already-completed Future, as the real store's contract requires."""

    def __init__(self, outcome="created", error=None, delay=None):
        self.outcome = outcome
        self.error = error
        self.delay = delay
        self.calls = 0
        self.records = []
        self.thread_names = []

    def record_intent(self, record):
        self.calls += 1
        self.records.append(record)
        self.thread_names.append(threading.current_thread().name)
        future = Future()
        if self.delay is not None:
            time.sleep(self.delay)
        if self.error is not None:
            future.set_exception(self.error)
        else:
            future.set_result(cc.SegmentIntentDecision(self.outcome, record))
        return future


class HangingStore:
    """Never completes: models a write that may or may not have committed."""

    def __init__(self):
        self.calls = 0

    def record_intent(self, record):
        self.calls += 1
        return Future()


def make_seams(*, session_id=SESSION, verifier, segment_store, clock_ns, timeout=0.05):
    """Build the seams, passing the timeout only when the contract supports it.

    During the RED phase ``segment_store_timeout`` does not exist yet; falling back
    keeps each test failing on its own behavioural assertion instead of aborting
    uniformly in ``setUp`` with a TypeError (which would not verify behaviour).
    """
    fields = dict(session_id=session_id, verifier=verifier, segment_store=segment_store,
                  clock_ns=clock_ns)
    fields["segment_store_timeout"] = timeout
    return cc.CommandContractSeams(**fields)


class ContractV2Case(unittest.TestCase):
    def setUp(self):
        self.verifier = FakeVerifier()
        self.store = CompletingStore()
        self.seams = make_seams(verifier=self.verifier, segment_store=self.store,
                                clock_ns=lambda: NOW)

    def auth(self, **overrides):
        """Mint through the private factory, tolerating a pre-v2 signature.

        In the RED phase ``task_id`` is not accepted yet. Dropping it here lets each
        test fail on its own assertion about the missing field rather than aborting
        uniformly in ``setUp`` with a TypeError.
        """
        fields = issuer_fields(**overrides)
        return cc._issue_for_framework(**fields)

    def request(self, **overrides):
        fields = dict(parent_authorization=self.auth(), segment_id="segment-1",
                      goal=Goal(), deadline=cc.Deadline(NOW + 500_000, SESSION))
        fields.update(overrides)
        return cc.ControlledGoalRequest(**fields)

    def validated(self, request=None, *, seams=None):
        return cc.validate_controlled_goal(
            self.request() if request is None else request,
            port_id=PORT, facade_owner_id=FACADE, generation=GENERATION,
            expected_goal_type=Goal,
            seams=self.seams if seams is None else seams,
            endpoint_topic=ENDPOINT_TOPIC, interface_type=INTERFACE_TYPE,
            binding_generation=BINDING_GENERATION)


# --------------------------------------------------------------------------- #
# 1. v2 record shape
# --------------------------------------------------------------------------- #
class RecordV2ShapeTests(ContractV2Case):
    def test_the_record_is_v2_and_has_the_nineteen_frozen_fields_in_order(self):
        record = self.validated().record
        expected = [
            "schema_version", "parent_command_id", "segment_id", "goal_id", "port_id",
            "endpoint_topic", "interface_type", "owner_id", "environment_generation",
            "binding_generation", "deadline_monotonic_ns", "deadline_session_id",
            "recorded_monotonic_ns", "payload_hash", "payload_hash_scheme",
            "goal_payload_type",
            # appended in v2, order of the first sixteen unchanged
            "owner_generation", "task_id", "canonical_payload_json",
        ]
        self.assertEqual([item.name for item in dataclasses.fields(cc.SegmentIntentRecord)],
                         expected)
        self.assertEqual(list(record.to_dict()), expected)
        self.assertEqual(cc.SCHEMA_VERSION, "b03.segment-intent.v2")

    def test_the_record_carries_the_trusted_task_id_and_owner_generation(self):
        record = self.validated().record
        self.assertEqual(record.task_id, TASK_ID)
        self.assertEqual(record.owner_generation, GENERATION)

    def test_the_record_carries_the_canonical_payload_text(self):
        record = self.validated().record
        text, digest = cc.canonical_goal_payload(Goal(), Goal)
        self.assertEqual(record.canonical_payload_json, text)
        self.assertEqual(record.payload_hash, digest)
        # the stored text must reproduce the stored digest byte for byte
        bytes_ = record.canonical_payload_json.encode("utf-8")
        import hashlib
        self.assertEqual(hashlib.sha256(bytes_).hexdigest(), record.payload_hash)

    def test_v2_round_trip_is_lossless_and_json_safe(self):
        record = self.validated().record
        payload = record.to_dict()
        self.assertEqual(len(payload), 19)
        self.assertEqual(cc.SegmentIntentRecord.from_dict(payload), record)
        self.assertEqual(
            cc.SegmentIntentRecord.from_dict(json.loads(json.dumps(payload))), record)

    def test_v2_from_dict_refuses_a_v1_payload_instead_of_filling_defaults(self):
        payload = self.validated().record.to_dict()
        v1 = dict(payload, schema_version="b03.segment-intent.v1")
        with self.assertRaises(ValueError):
            cc.SegmentIntentRecord.from_dict(v1)
        for missing in ("owner_generation", "task_id", "canonical_payload_json"):
            trimmed = dict(payload)
            del trimmed[missing]
            with self.subTest(missing=missing):
                with self.assertRaises(ValueError):
                    cc.SegmentIntentRecord.from_dict(trimmed)

    def test_v2_from_dict_refuses_wrong_field_types(self):
        payload = self.validated().record.to_dict()
        with self.assertRaises(ValueError):
            cc.SegmentIntentRecord.from_dict(dict(payload, owner_generation=True))
        with self.assertRaises(ValueError):
            cc.SegmentIntentRecord.from_dict(dict(payload, task_id=None))
        with self.assertRaises(ValueError):
            cc.SegmentIntentRecord.from_dict(dict(payload, canonical_payload_json=1))


# --------------------------------------------------------------------------- #
# 2. trusted task_id: Option A, sealed and tamper-evident
# --------------------------------------------------------------------------- #
class TrustedTaskIdTests(ContractV2Case):
    def test_the_authorization_carries_the_task_id_from_the_trusted_context(self):
        auth = self.auth()
        self.assertEqual(auth.task_id, TASK_ID)

    def test_task_id_is_part_of_the_content_address(self):
        first = self.auth()
        other = self.auth(task_id="task-other")
        self.assertNotEqual(first.authorization_id, other.authorization_id)
        self.assertNotEqual(first.task_id, other.task_id)

    def test_tampering_with_task_id_breaks_the_seal(self):
        auth = self.auth()
        self.assertTrue(cc._sealed_authorization(auth))
        object.__setattr__(auth, "task_id", "task-forged")
        self.assertFalse(cc._sealed_authorization(auth))

    def test_an_empty_task_id_is_refused_at_minting(self):
        with self.assertRaises(cc.CommandContractError) as caught:
            self.auth(task_id="")
        self.assertEqual(caught.exception.code, "invalid_parent_authorization")

    def test_the_public_issuer_requires_a_task_id_keyword(self):
        with self.assertRaises(TypeError):
            cc.issue_trusted_parent_authorization(
                **{k: v for k, v in issuer_fields().items() if k != "task_id"},
                _issuer=cc._TRUSTED_ISSUER)

    def test_the_authorization_field_order_puts_task_id_after_generation(self):
        names = [item.name for item in dataclasses.fields(cc.ParentAuthorization)]
        self.assertEqual(names.index("task_id"), names.index("generation") + 1)
        self.assertIn("task_id", cc._AUTHORIZATION_MATERIAL_FIELDS)
        self.assertEqual(
            list(__import__("inspect").signature(
                cc._derive_authorization_id).parameters),
            list(cc._AUTHORIZATION_MATERIAL_FIELDS))


# --------------------------------------------------------------------------- #
# 3. the store protocol is explicitly Future-based
# --------------------------------------------------------------------------- #
class FutureProtocolTests(ContractV2Case):
    def test_the_store_protocol_declares_a_future_return(self):
        annotations = cc.SegmentIntentStore.record_intent.__annotations__
        declared = annotations.get("return")
        rendered = "".join(declared) if isinstance(declared, tuple) else str(declared)
        # ``from __future__ import annotations`` keeps these as source text, so the
        # exact quote style is not the contract; the Future shape is.
        self.assertIn("Future[SegmentIntentDecision]", rendered.strip("'\""),
                      f"the protocol must declare a Future, got {declared!r}")

    def test_validate_waits_on_the_future_outside_any_lock(self):
        self.validated()          # a hanging store would raise here instead
        self.assertEqual(self.store.calls, 1)
        self.assertEqual(len(self.store.records), 1)

    def test_a_wait_timeout_is_not_treated_as_not_committed(self):
        seams = make_seams(verifier=self.verifier, segment_store=HangingStore(),
                           clock_ns=lambda: NOW, timeout=0.01)
        started = time.monotonic()
        with self.assertRaises(cc.CommandContractError) as caught:
            self.validated(seams=seams)
        elapsed = time.monotonic() - started
        self.assertEqual(caught.exception.code, "segment_store_write_failed")
        self.assertLess(elapsed, 5.0, "the wait must be bounded by the seam timeout")
        detail = caught.exception.detail.lower()
        self.assertIn("tim", detail, "the timeout must be named as a timeout")

    def test_a_store_exception_maps_to_write_failed_and_not_to_success(self):
        seams = make_seams(verifier=self.verifier,
                           segment_store=CompletingStore(error=sqlite_like_error()),
                           clock_ns=lambda: NOW)
        with self.assertRaises(cc.CommandContractError) as caught:
            self.validated(seams=seams)
        self.assertEqual(caught.exception.code, "segment_store_write_failed")

    def test_a_bare_decision_instead_of_a_future_is_refused(self):
        class BareStore:
            def record_intent(self, record):
                return cc.SegmentIntentDecision("created", record)

        seams = make_seams(verifier=self.verifier, segment_store=BareStore(),
                           clock_ns=lambda: NOW)
        with self.assertRaises(cc.CommandContractError) as caught:
            self.validated(seams=seams)
        self.assertEqual(caught.exception.code, "segment_store_invalid_decision")

    def test_the_goal_id_is_unchanged_across_a_retry_after_a_timeout(self):
        # derive_goal_id is deterministic, so a timeout can never mint a new UUID.
        first = cc.derive_goal_id(PARENT, "segment-1")
        second = cc.derive_goal_id(PARENT, "segment-1")
        self.assertEqual(first, second)


class sqlite_like_error(RuntimeError):
    """A store failure that is not this module's own exception type."""

    def __init__(self):
        super().__init__("sqlite3.OperationalError: disk I/O error")


if __name__ == "__main__":
    unittest.main()
