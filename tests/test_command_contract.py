"""B03 §3: the command contract refuses forged control and records intent once.

Contract v2 (R1-R6): reproducible goal digests, one exclusive copy per validation,
idempotent segment-store decisions, delegated operation references and binding
metadata in the record.
"""
from __future__ import annotations

import ast
import dataclasses
import inspect
import json
import math
import pathlib
import sys
import time
import unittest
from concurrent.futures import Future
from types import SimpleNamespace

from astrbot_ex.core.environments import command_contract as cc

PARENT = "0123456789abcdef0123456789abcdef"
#: v2: the trusted task identity carried by the parent authorization.
TASK_ID = "task-7f3a91"
OWNER = "fedcba9876543210fedcba9876543210"
OTHER_OWNER = "00112233445566778899aabbccddeeff"
SESSION = "session-alpha"
OTHER_SESSION = "session-beta"
GENERATION = 3
NOW = 1_000_000_000_000
LATER = NOW + 10 ** 9
ENDPOINT_TOPIC = "/arm_controller/joint_trajectory"
INTERFACE_TYPE = "control_msgs/msg/JointTrajectory"
BINDING_GENERATION = 7
#: Step 2: the authorization is scoped to the ROS facade instance and the bound port.
FACADE = "facade-0123456789abcdef01234567"
OTHER_FACADE = "facade-fedcba9876543210fedcba98"
PORT = "arm"
OTHER_PORT = "base"
ENVIRONMENT_GENERATION = GENERATION
OTHER_ENVIRONMENT_GENERATION = GENERATION + 1


class Goal:
    """Stand-in for a rosidl Goal: valid for isinstance, expanded from __dict__."""

    def __init__(self, positions=(0.1, 0.2, 0.3)):
        self.positions = list(positions)


class AltGoal(Goal):
    """Same fields as Goal, different type: the type must enter the digest."""


class UncopyableGoal:
    """A goal whose exclusive copy cannot be taken (R2)."""

    def __init__(self):
        self.positions = [0.1]

    def __deepcopy__(self, memo):
        raise RuntimeError("no copy for you")


class FakeVerifier:
    """Test double only: records the call, then answers with a declared decision."""

    def __init__(self, verified=True, reason="", error=None):
        self.verified = verified
        self.reason = reason
        self.error = error
        self.calls = []

    def verify(self, authorization, *, port_id, facade_owner_id, generation,
               endpoint_topic=None, interface_type=None, binding_generation=None,
               now_monotonic_ns):
        self.calls.append(dict(authorization=authorization, port_id=port_id,
                               facade_owner_id=facade_owner_id, generation=generation,
                               endpoint_topic=endpoint_topic, interface_type=interface_type,
                               binding_generation=binding_generation,
                               now_monotonic_ns=now_monotonic_ns))
        if self.error is not None:
            raise self.error
        return cc.VerificationDecision(self.verified, self.reason)


class TruthyVerifier:
    """Test double only: returns a bare bool, which is not a VerificationDecision."""

    def verify(self, authorization, *, port_id, facade_owner_id, generation,
               endpoint_topic=None, interface_type=None, binding_generation=None,
               now_monotonic_ns):
        return True


class FakeStore:
    """Test double only: the real segment store lands in the next step."""

    def __init__(self, error=None, outcome="created", reason="", decision_factory=None):
        self.error = error
        self.outcome = outcome
        self.reason = reason
        self.decision_factory = decision_factory
        self.calls = 0
        self.records = []

    def record_intent(self, record):
        """v2: the protocol returns a Future; complete it before returning."""
        self.calls += 1
        if self.error is not None:
            raise self.error
        self.records.append(record)
        future = Future()
        if self.decision_factory is not None:
            future.set_result(self.decision_factory(record))
        else:
            future.set_result(cc.SegmentIntentDecision(self.outcome, record, self.reason))
        return future


class MutatingStore(FakeStore):
    """Test double only: mutates the caller's original goal during the write."""

    def __init__(self, goal):
        super().__init__()
        self.goal = goal

    def record_intent(self, record):
        self.goal.positions.append(42.0)
        return super().record_intent(record)


class FakeOperation:
    """Test double only: stands in for RosCommandOperation in ControlledGoalRef."""

    def __init__(self, accepted=None, state="queued", result_status=None,
                 cancel_state=None, feedback_count=2, done=False):
        self.operation_id = "operation-1"
        self.goal_id = "a" * 32
        self.accepted = accepted
        self.state = state
        self.result_status = result_status
        self.cancel_state = cancel_state
        self.feedback_count = feedback_count
        self.done = done
        self.physical_stop_confirmed = True  # must be ignored: only a real stop counts
        self.cancelled = False
        self.feedback = ["feedback-1", "feedback-2"]

    def snapshot(self):
        return {"operation_id": self.operation_id, "state": self.state,
                "accepted": self.accepted, "done": self.done}

    def result(self, timeout=None):
        return ("result", timeout)

    def take_feedback(self):
        return self.feedback.pop(0)

    def cancel(self):
        self.cancelled = True
        self.cancel_state = "cancelling"
        return True


_UNSET = object()


def _issuer_fields(**overrides):
    """The full step-2 issuance payload; every field is required."""
    fields = dict(parent_command_id=PARENT, owner_id=OWNER, generation=GENERATION,
                  task_id=TASK_ID,
                  facade_owner_id=FACADE, port_id=PORT,
                  endpoint_topic=ENDPOINT_TOPIC, interface_type=INTERFACE_TYPE,
                  environment_generation=ENVIRONMENT_GENERATION,
                  binding_generation=BINDING_GENERATION,
                  resources=("arm",), expires_monotonic_ns=LATER, session_id=SESSION)
    fields.update(overrides)
    return fields


class ContractCase(unittest.TestCase):
    def setUp(self):
        self.verifier = FakeVerifier()
        self.store = FakeStore()
        self.seams = cc.CommandContractSeams(session_id=SESSION, verifier=self.verifier,
                                             segment_store=self.store, clock_ns=lambda: NOW)

    def auth(self, **overrides):
        # Step 2: the authorization also names the ROS facade, the bound port and
        # both generations; every field is part of the content address.
        return cc._issue_for_framework(**_issuer_fields(**overrides))

    def request(self, **overrides):
        fields = dict(parent_authorization=self.auth(), segment_id="segment-1",
                      goal=Goal(), deadline=cc.Deadline(NOW + 500_000, SESSION))
        fields.update(overrides)
        return cc.ControlledGoalRequest(**fields)

    def validated(self, request=None, *, seams=_UNSET, port_id="arm", facade_owner_id=FACADE,
                  generation=GENERATION, expected_goal_type=Goal,
                  endpoint_topic=ENDPOINT_TOPIC, interface_type=INTERFACE_TYPE,
                  binding_generation=BINDING_GENERATION):
        return cc.validate_controlled_goal(
            self.request() if request is None else request,
            port_id=port_id, facade_owner_id=facade_owner_id, generation=generation,
            expected_goal_type=expected_goal_type,
            seams=self.seams if seams is _UNSET else seams,
            endpoint_topic=endpoint_topic, interface_type=interface_type,
            binding_generation=binding_generation)

    def rejection(self, code, request=None, store_calls=0, **options):
        with self.assertRaises(cc.CommandContractError) as caught:
            self.validated(request, **options)
        self.assertEqual(caught.exception.code, code, str(caught.exception))
        self.assertEqual(self.store.calls, store_calls,
                         "the segment store call count must match the contract step")
        return caught.exception


class ErrorTypeTests(unittest.TestCase):
    def test_error_carries_code_field_and_detail(self):
        exc = cc.CommandContractError("invalid_segment_id", "segment_id", "bad segment")
        self.assertIsInstance(exc, Exception)
        self.assertEqual(exc.code, "invalid_segment_id")
        self.assertEqual(exc.field_name, "segment_id")
        self.assertEqual(exc.detail, "bad segment")
        self.assertIn("invalid_segment_id", str(exc))
        self.assertIn("segment_id", str(exc))
        self.assertIn("bad segment", str(exc))

    def test_defaults_are_readable(self):
        exc = cc.CommandContractError("port_not_bound")
        self.assertEqual((exc.field_name, exc.detail), ("", ""))
        self.assertEqual(str(exc), "port_not_bound")

    def test_unknown_code_is_a_programming_error(self):
        with self.assertRaises(ValueError):
            cc.CommandContractError("not_a_b03_code")

    def test_only_submit_rejected_is_an_open_code_family(self):
        exc = cc.CommandContractError("submit_rejected:runtime_inactive", "submit", "gate")
        self.assertEqual(exc.code, "submit_rejected:runtime_inactive")

    def test_v2_error_codes_are_in_the_closed_set(self):
        for code in ("goal_not_serializable", "goal_copy_failed", "segment_already_recorded",
                     "segment_identity_conflict", "segment_store_invalid_decision",
                     "invalid_contract_seams"):
            with self.subTest(code=code):
                self.assertEqual(cc.CommandContractError(code).code, code)


class ModuleBoundaryTests(unittest.TestCase):
    def test_module_imports_only_the_standard_library(self):
        source = pathlib.Path(cc.__file__).read_text(encoding="utf-8")
        roots = set()
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                roots.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                roots.add(node.module.split(".")[0])
        self.assertLessEqual(roots, sys.stdlib_module_names,
                             "command_contract must stay standard-library only")
        self.assertNotIn("rclpy", source)
        self.assertNotIn("ros2", source.lower())
        self.assertIn("never imports ROS", source)

    def test_docstring_states_the_honest_boundaries(self):
        docstring = cc.__doc__ or ""
        self.assertIn("not* an in-process security boundary", docstring)
        self.assertIn("segment_already_recorded", docstring)
        self.assertIn("binding_generation", docstring)


class AuthorizationAuditTests(unittest.TestCase):
    """R5: private names are not a boundary, so keep accidental wiring visible."""

    def test_no_environment_module_references_the_private_minter(self):
        environments = pathlib.Path(cc.__file__).resolve().parent
        audited = [path for path in environments.rglob("*.py")
                   if path.resolve() != pathlib.Path(cc.__file__).resolve()]
        self.assertGreater(len(audited), 1)
        for path in audited:
            source = path.read_text(encoding="utf-8")
            with self.subTest(path=str(path)):
                self.assertNotIn(
                    "_issue_for_framework", source,
                    "private names are not a security boundary; audit real wiring instead")


class AuthorizationTests(ContractCase):
    def test_direct_construction_is_not_trusted(self):
        forged = cc.ParentAuthorization(
            authorization_id=PARENT, parent_command_id=PARENT, owner_id=OWNER,
            generation=GENERATION, task_id=TASK_ID, facade_owner_id=FACADE, port_id=PORT,
            endpoint_topic=ENDPOINT_TOPIC, interface_type=INTERFACE_TYPE,
            environment_generation=ENVIRONMENT_GENERATION,
            binding_generation=BINDING_GENERATION,
            resources=("arm",), expires_monotonic_ns=LATER,
            session_id=SESSION)
        self.rejection("invalid_parent_authorization",
                       self.request(parent_authorization=forged))

    def test_dict_is_not_an_authorization(self):
        forged = dict(authorization_id=PARENT, parent_command_id=PARENT, owner_id=OWNER,
                      generation=GENERATION, resources=("arm",),
                      expires_monotonic_ns=LATER, session_id=SESSION)
        self.rejection("invalid_parent_authorization",
                       self.request(parent_authorization=forged))

    def test_boolean_is_not_an_authorization(self):
        self.rejection("invalid_parent_authorization",
                       self.request(parent_authorization=True))
        self.rejection("invalid_parent_authorization",
                       self.request(parent_authorization=False))

    def test_string_is_not_an_authorization(self):
        self.rejection("invalid_parent_authorization",
                       self.request(parent_authorization="trusted"))

    def test_lookalike_object_is_not_an_authorization(self):
        forged = SimpleNamespace(authorization_id=PARENT, parent_command_id=PARENT,
                                 owner_id=OWNER, generation=GENERATION,
                                 resources=("arm",), expires_monotonic_ns=LATER,
                                 session_id=SESSION)
        self.rejection("invalid_parent_authorization",
                       self.request(parent_authorization=forged))

    def test_missing_authorization(self):
        self.rejection("missing_parent_authorization",
                       self.request(parent_authorization=None))

    def test_public_issuer_rejects_external_callers(self):
        with self.assertRaises(cc.CommandContractError) as caught:
            cc.issue_trusted_parent_authorization(**_issuer_fields())
        self.assertEqual(caught.exception.code, "invalid_parent_authorization")

    def test_boolean_switch_cannot_mint_authorization(self):
        for token in (True, False, 1, "trusted", object()):
            with self.subTest(token=token):
                with self.assertRaises(cc.CommandContractError) as caught:
                    cc.issue_trusted_parent_authorization(**_issuer_fields(), _issuer=token)
                self.assertEqual(caught.exception.code, "invalid_parent_authorization")

    def test_resealed_copy_loses_the_minted_identity(self):
        auth = self.auth()
        resealed = dataclasses.replace(auth, owner_id=OTHER_OWNER)
        self.rejection("invalid_parent_authorization",
                       self.request(parent_authorization=resealed))

    def test_predicted_id_alone_does_not_mint(self):
        # A determined caller can recompute the content address; the seal is what is missing.
        authorization_id = cc._derive_authorization_id(
            PARENT, OWNER, GENERATION, TASK_ID, FACADE, PORT, ENDPOINT_TOPIC,
            INTERFACE_TYPE, ENVIRONMENT_GENERATION, BINDING_GENERATION, ("arm",), LATER,
            SESSION)
        forged = cc.ParentAuthorization(
            authorization_id=authorization_id, parent_command_id=PARENT, owner_id=OWNER,
            generation=GENERATION, task_id=TASK_ID, facade_owner_id=FACADE, port_id=PORT,
            endpoint_topic=ENDPOINT_TOPIC, interface_type=INTERFACE_TYPE,
            environment_generation=ENVIRONMENT_GENERATION,
            binding_generation=BINDING_GENERATION,
            resources=("arm",), expires_monotonic_ns=LATER,
            session_id=SESSION)
        self.rejection("invalid_parent_authorization",
                       self.request(parent_authorization=forged))

    def test_equality_and_repr_are_not_evidence_of_trust(self):
        auth = self.auth()
        clone = cc.ParentAuthorization(
            authorization_id=auth.authorization_id, parent_command_id=auth.parent_command_id,
            owner_id=auth.owner_id, generation=auth.generation, task_id=auth.task_id,
            facade_owner_id=auth.facade_owner_id, port_id=auth.port_id,
            endpoint_topic=auth.endpoint_topic, interface_type=auth.interface_type,
            environment_generation=auth.environment_generation,
            binding_generation=auth.binding_generation,
            resources=auth.resources,
            expires_monotonic_ns=auth.expires_monotonic_ns, session_id=auth.session_id)
        self.assertNotIn("_minted", repr(auth))
        self.assertEqual(clone, auth)
        self.rejection("invalid_parent_authorization",
                       self.request(parent_authorization=clone))

    def test_private_minter_refuses_invalid_identity_fields(self):
        for overrides in (dict(parent_command_id=""), dict(owner_id=""), dict(session_id=""),
                          dict(generation=-1), dict(generation=True),
                          dict(expires_monotonic_ns=True), dict(resources=("arm", 3)),
                          dict(resources="arm")):
            with self.subTest(overrides=overrides):
                with self.assertRaises(cc.CommandContractError) as caught:
                    self.auth(**overrides)
                self.assertEqual(caught.exception.code, "invalid_parent_authorization")

    def test_minted_authorization_is_read_only(self):
        auth = self.auth()
        with self.assertRaises(dataclasses.FrozenInstanceError):
            auth.owner_id = OTHER_OWNER


class SeamTests(ContractCase):
    def test_wrong_seams_object_is_a_contract_error(self):
        for seams in (None, object(), SimpleNamespace(session_id=SESSION)):
            with self.subTest(seams=seams):
                rejection = self.rejection("invalid_contract_seams", seams=seams)
                self.assertEqual(rejection.field_name, "seams")

    def test_wrong_seams_is_reported_first(self):
        self.rejection("invalid_contract_seams", seams=None,
                       endpoint_topic=None)


class BindingTests(ContractCase):
    def test_missing_endpoint_topic_is_not_bound(self):
        for value in (None, "", 7, b"topic"):
            with self.subTest(value=value):
                self.rejection("port_not_bound", endpoint_topic=value)

    def test_missing_interface_type_is_not_bound(self):
        for value in (None, "", 7):
            with self.subTest(value=value):
                self.rejection("port_not_bound", interface_type=value)

    def test_missing_binding_generation_is_not_bound(self):
        for value in (None, True, "7", -1, 7.0):
            with self.subTest(value=value):
                self.rejection("port_not_bound", binding_generation=value)

    def test_binding_is_reported_before_the_authorization(self):
        self.rejection("port_not_bound",
                       self.request(parent_authorization=None), interface_type=None)


class SegmentTests(ContractCase):
    def test_goal_id_is_deterministic_lower_hex_32(self):
        first = cc.derive_goal_id(PARENT, "segment-1")
        second = cc.derive_goal_id(PARENT, "segment-1")
        self.assertEqual(first, second)
        self.assertRegex(first, r"\A[0-9a-f]{32}\Z")
        self.assertNotEqual(first, cc.derive_goal_id(PARENT, "segment-2"))
        self.assertNotEqual(first, cc.derive_goal_id("b" * 32, "segment-1"))

    def test_segment_identity_is_the_stable_pair(self):
        self.assertEqual(cc.segment_identity(PARENT, "segment-1"), (PARENT, "segment-1"))

    def test_goal_id_cannot_be_supplied_by_the_caller(self):
        self.assertEqual(list(inspect.signature(cc.derive_goal_id).parameters),
                         ["parent_command_id", "segment_id"])
        self.assertNotIn("goal_id", inspect.signature(cc.ControlledGoalRequest).parameters)
        self.assertFalse(hasattr(cc.ControlledGoalRequest(), "goal_id"))

    def test_missing_segment_id(self):
        self.rejection("missing_segment_id", self.request(segment_id=None))
        self.rejection("missing_segment_id", self.request(segment_id=""))

    def test_invalid_segment_id(self):
        for value in (7, True, b"segment-1", "seg ment", "seg#1", "-leading", ".dot",
                      "x" * 65):
            with self.subTest(value=value):
                self.rejection("invalid_segment_id", self.request(segment_id=value))

    def test_segment_id_boundary_of_64_characters_is_accepted(self):
        segment_id = "a" * 64
        validated = self.validated(self.request(segment_id=segment_id))
        self.assertEqual(validated.segment_id, segment_id)
        self.assertEqual(validated.record.segment_id, segment_id)


class DeadlineTests(ContractCase):
    def test_missing_deadline(self):
        self.rejection("missing_deadline", self.request(deadline=None))

    def test_boolean_monotonic_ns_is_not_finite(self):
        self.rejection("deadline_not_finite",
                       self.request(deadline=cc.Deadline(True, SESSION)))

    def test_non_integer_monotonic_ns_is_not_finite(self):
        for value in (1.5, "100", None, [1], object()):
            with self.subTest(value=value):
                self.rejection("deadline_not_finite",
                               self.request(deadline=cc.Deadline(value, SESSION)))

    def test_non_deadline_object_is_not_finite(self):
        self.rejection("deadline_not_finite",
                       self.request(deadline=dict(monotonic_ns=NOW + 1, session_id=SESSION)))
        self.rejection("deadline_not_finite", self.request(deadline=987654321))

    def test_deadline_at_or_before_now_is_expired(self):
        self.rejection("deadline_expired",
                       self.request(deadline=cc.Deadline(NOW, SESSION)))
        self.rejection("deadline_expired",
                       self.request(deadline=cc.Deadline(NOW - 1, SESSION)))

    def test_deadline_session_must_match_the_seam(self):
        self.rejection("deadline_session_mismatch",
                       self.request(deadline=cc.Deadline(NOW + 500_000, OTHER_SESSION)))

    def test_clock_is_injectable(self):
        clock_seams = dataclasses.replace(self.seams, clock_ns=lambda: NOW + 500_000)
        self.rejection("deadline_expired", self.request(), seams=clock_seams)

    def test_broken_clock_is_not_finite(self):
        for clock in (lambda: True, lambda: 1.5, lambda: "1e12", None,
                      lambda: 1 / 0):
            with self.subTest(clock=clock):
                self.rejection("deadline_not_finite",
                               seams=dataclasses.replace(self.seams, clock_ns=clock))


class SessionTests(ContractCase):
    def test_authorization_session_must_match_the_seam(self):
        self.rejection("session_mismatch",
                       self.request(parent_authorization=self.auth(session_id=OTHER_SESSION)))

    def test_seam_without_session_rejects_every_controlled_send(self):
        self.rejection("session_mismatch", self.request(),
                       seams=dataclasses.replace(self.seams, session_id=None))
        self.rejection("session_mismatch", self.request(),
                       seams=dataclasses.replace(self.seams, session_id=""))

    def test_default_empty_seams_reject_every_controlled_send(self):
        auth = self.auth(expires_monotonic_ns=time.monotonic_ns() + 10 ** 9)
        self.rejection("session_mismatch",
                       self.request(parent_authorization=auth), seams=cc.CommandContractSeams())


class GoalTests(ContractCase):
    def test_missing_goal(self):
        self.rejection("missing_goal", self.request(goal=None))

    def test_port_without_goal_type_is_unavailable(self):
        self.rejection("goal_type_unavailable", expected_goal_type=None)
        self.rejection("goal_type_unavailable", expected_goal_type=SimpleNamespace(Goal=Goal))

    def test_wrong_goal_type(self):
        self.rejection("invalid_goal_type", self.request(goal={"positions": [0.1]}))
        self.rejection("invalid_goal_type", self.request(goal="goal"))


class CanonicalPayloadTests(unittest.TestCase):
    def test_payload_is_deterministic_for_equal_instances(self):
        first_text, first_hash = cc.canonical_goal_payload(Goal((0.4, 0.5)), Goal)
        second_text, second_hash = cc.canonical_goal_payload(Goal((0.4, 0.5)), Goal)
        self.assertEqual(first_text, second_text)
        self.assertEqual(first_hash, second_hash)
        self.assertRegex(first_hash, r"\A[0-9a-f]{64}\Z")

    def test_root_carries_the_goal_type_and_fields(self):
        text, _ = cc.canonical_goal_payload(Goal((0.1, 0.2)), Goal)
        payload = json.loads(text)
        self.assertEqual(payload, {
            "__type__": f"{Goal.__module__}.{Goal.__qualname__}",
            "fields": {"positions": [0.1, 0.2]}})

    def test_type_is_part_of_the_digest(self):
        _, goal_hash = cc.canonical_goal_payload(Goal((0.4,)), Goal)
        _, alt_hash = cc.canonical_goal_payload(AltGoal((0.4,)), Goal)
        self.assertNotEqual(goal_hash, alt_hash)

    def test_mapping_key_order_does_not_matter(self):
        first = cc.canonical_goal_payload({"a": 2, "b": 1}, dict)
        second = cc.canonical_goal_payload({"b": 1, "a": 2}, dict)
        self.assertEqual(first, second)

    def test_sequence_order_is_preserved(self):
        first = cc.canonical_goal_payload({"positions": [1, 2]}, dict)
        second = cc.canonical_goal_payload({"positions": [2, 1]}, dict)
        self.assertNotEqual(first[1], second[1])

    def test_bytes_are_hex_encoded(self):
        text, _ = cc.canonical_goal_payload(Goal((b"\x00\x01",)), Goal)
        self.assertEqual(json.loads(text)["fields"], {"positions": [{"$bytes": "0001"}]})

    def test_non_finite_floats_are_rejected(self):
        for value in (math.nan, math.inf, -math.inf):
            with self.subTest(value=value):
                with self.assertRaises(cc.CommandContractError) as caught:
                    cc.canonical_goal_payload(Goal((value,)), Goal)
                self.assertEqual(caught.exception.code, "goal_not_serializable")

    def test_unserializable_values_are_rejected(self):
        for value in (object(), len, 1 + 2j, {1, 2}, frozenset()):
            with self.subTest(value=value):
                with self.assertRaises(cc.CommandContractError) as caught:
                    cc.canonical_goal_payload(Goal((value,)), Goal)
                self.assertEqual(caught.exception.code, "goal_not_serializable")

    def test_cycles_are_rejected(self):
        goal = Goal()
        goal.positions = [goal]
        with self.assertRaises(cc.CommandContractError) as caught:
            cc.canonical_goal_payload(goal, Goal)
        self.assertEqual(caught.exception.code, "goal_not_serializable")

    def test_shared_non_cyclic_values_are_accepted(self):
        shared = [0.1, 0.2]
        text, _ = cc.canonical_goal_payload(Goal((shared, shared)), Goal)
        self.assertEqual(json.loads(text)["fields"],
                         {"positions": [[0.1, 0.2], [0.1, 0.2]]})

    def test_depth_limit_is_enforced(self):
        nested = []
        for _ in range(cc.MAX_PAYLOAD_DEPTH + 6):
            nested = [nested]
        with self.assertRaises(cc.CommandContractError) as caught:
            cc.canonical_goal_payload(nested, list)
        self.assertEqual(caught.exception.code, "goal_not_serializable")

    def test_non_string_mapping_keys_are_rejected(self):
        with self.assertRaises(cc.CommandContractError) as caught:
            cc.canonical_goal_payload({"outer": {1: "value"}}, dict)
        self.assertEqual(caught.exception.code, "goal_not_serializable")

    def test_wrong_goal_type_is_not_serialized(self):
        with self.assertRaises(cc.CommandContractError) as caught:
            cc.canonical_goal_payload(Goal(), None)
        self.assertEqual(caught.exception.code, "goal_type_unavailable")
        with self.assertRaises(cc.CommandContractError) as caught:
            cc.canonical_goal_payload(Goal(), dict)
        self.assertEqual(caught.exception.code, "invalid_goal_type")


class VerifierTests(ContractCase):
    def test_unwired_verifier_never_passes(self):
        self.rejection("authorization_verifier_unwired",
                       seams=dataclasses.replace(self.seams, verifier=None))
        self.assertEqual(self.verifier.calls, [])

    def test_unverified_decision_rejects(self):
        rejection = self.rejection(
            "authorization_not_verified",
            seams=dataclasses.replace(self.seams,
                                      verifier=FakeVerifier(verified=False, reason="revoked")))
        self.assertIn("revoked", rejection.detail)

    def test_bare_truthy_verifier_result_is_not_verified(self):
        self.rejection("authorization_not_verified",
                       seams=dataclasses.replace(self.seams, verifier=TruthyVerifier()))

    def test_crashing_verifier_fails_closed(self):
        rejection = self.rejection(
            "authorization_not_verified",
            seams=dataclasses.replace(
                self.seams, verifier=FakeVerifier(error=RuntimeError("ledger offline"))))
        self.assertIn("ledger offline", rejection.detail)

    def test_verifier_is_not_called_when_an_earlier_step_rejects(self):
        self.rejection("invalid_segment_id", self.request(segment_id="bad segment"))
        self.assertEqual(self.verifier.calls, [])

    def test_verifier_receives_the_port_identity_and_the_injected_clock(self):
        self.validated()
        self.assertEqual(len(self.verifier.calls), 1)
        call = self.verifier.calls[0]
        self.assertEqual(call["port_id"], "arm")
        self.assertEqual(call["facade_owner_id"], FACADE)
        self.assertEqual(call["generation"], GENERATION)
        self.assertEqual(call["now_monotonic_ns"], NOW)
        # Step 2: the effective binding facts travel with the verification call so
        # the verifier can compare them with the registered port, not trust the copy.
        self.assertEqual(call["endpoint_topic"], ENDPOINT_TOPIC)
        self.assertEqual(call["interface_type"], INTERFACE_TYPE)
        self.assertEqual(call["binding_generation"], BINDING_GENERATION)
        self.assertEqual(call["authorization"].owner_id, OWNER)


class StoreTests(ContractCase):
    def test_unwired_store_never_passes(self):
        self.rejection("segment_store_unwired",
                       seams=dataclasses.replace(self.seams, segment_store=None))
        self.assertEqual(len(self.verifier.calls), 1)

    def test_store_failure_is_not_a_success(self):
        self.store.error = OSError("disk")
        rejection = self.rejection("segment_store_write_failed", store_calls=1)
        self.assertEqual(self.store.records, [])
        self.assertIn("disk", rejection.detail)

    def test_created_decision_returns_no_record_copy_confusion(self):
        validated = self.validated()
        self.assertEqual((self.store.calls, len(self.store.records)), (1, 1))
        self.assertIs(self.store.records[0], validated.record)
        self.assertIs(validated.already_recorded, False)

    def test_created_decision_with_a_different_record_is_invalid(self):
        self.store.decision_factory = lambda record: cc.SegmentIntentDecision(
            "created", dataclasses.replace(record, port_id="other"))
        self.rejection("segment_store_invalid_decision", store_calls=1)

    def test_existing_matching_segment_is_marked_for_safe_reuse(self):
        self.store.decision_factory = lambda record: cc.SegmentIntentDecision(
            "existing", dataclasses.replace(
                record, recorded_monotonic_ns=record.recorded_monotonic_ns - 5))
        result = self.validated()
        self.assertTrue(result.already_recorded)
        self.assertEqual(result.goal_id, cc.derive_goal_id(PARENT, "segment-1"))

    def test_existing_with_a_different_identity_is_a_conflict(self):
        self.store.decision_factory = lambda record: cc.SegmentIntentDecision(
            "existing", dataclasses.replace(record, goal_id="b" * 32))
        self.rejection("segment_identity_conflict", store_calls=1)

    def test_existing_with_a_different_payload_is_a_conflict(self):
        self.store.decision_factory = lambda record: cc.SegmentIntentDecision(
            "existing", dataclasses.replace(record, payload_hash="c" * 64))
        self.rejection("segment_identity_conflict", store_calls=1)

    def test_conflict_outcome_is_refused(self):
        self.store.outcome = "conflict"
        self.rejection("segment_identity_conflict", store_calls=1)

    def test_non_decision_replies_are_invalid(self):
        factories = (
            lambda record: None,
            lambda record: True,
            lambda record: SimpleNamespace(outcome="created", record=record),
            lambda record: cc.SegmentIntentDecision("bogus", record),
            lambda record: cc.SegmentIntentDecision("created", "not-a-record"),
        )
        for factory in factories:
            with self.subTest(factory=factory):
                self.store.decision_factory = factory
                with self.assertRaises(cc.CommandContractError) as caught:
                    self.validated()
                self.assertEqual(caught.exception.code, "segment_store_invalid_decision")


class OwnershipTests(ContractCase):
    """Step 10 now scopes to the facade instance and the environment generation.

    The plugin owner/generation is deliberately *not* compared here: ``facade_owner_id``
    is the facade's random instance id, not an OwnerBinding, so comparing them would let
    one identity impersonate the other. The real registry comparison belongs to the
    wired verifier; the transfer is asserted below so the move stays visible.
    """

    def test_facade_scope_mismatch(self):
        self.rejection("authorization_scope_mismatch",
                       self.request(parent_authorization=self.auth(facade_owner_id=OTHER_FACADE)))

    def test_environment_generation_mismatch(self):
        self.rejection("authorization_scope_mismatch",
                       self.request(parent_authorization=self.auth(
                           environment_generation=OTHER_ENVIRONMENT_GENERATION)))

    def test_boolean_generation_never_matches(self):
        self.rejection("authorization_scope_mismatch", self.request(),
                       generation=True)

    def test_plugin_owner_and_generation_are_no_longer_contract_level(self):
        # A wrong plugin owner is a real registry fact, not a content-address fact:
        # the wired verifier refuses it. The contract must not pretend to check it.
        validated = self.validated(
            self.request(parent_authorization=self.auth(owner_id=OTHER_OWNER,
                                                        generation=GENERATION + 1)))
        self.assertEqual(validated.record.owner_id, OTHER_OWNER)
        self.assertEqual(len(self.verifier.calls), 1)

    def test_expired_authorization(self):
        self.rejection("authorization_expired",
                       self.request(parent_authorization=self.auth(expires_monotonic_ns=NOW)))
        self.rejection("authorization_expired",
                       self.request(parent_authorization=self.auth(expires_monotonic_ns=NOW - 1)))


class ValidationOrderTests(ContractCase):
    def test_expired_authorization_is_reported_before_the_segment(self):
        request = self.request(parent_authorization=self.auth(expires_monotonic_ns=NOW),
                               segment_id="bad segment")
        self.rejection("authorization_expired", request)

    def test_segment_is_reported_before_the_goal(self):
        self.rejection("invalid_segment_id",
                       self.request(segment_id="bad segment", goal=None))

    def test_goal_is_reported_before_the_deadline(self):
        self.rejection("missing_goal", self.request(goal=None, deadline=None))

    def test_deadline_is_reported_before_the_owner(self):
        self.rejection("missing_deadline",
                       self.request(deadline=None,
                                   parent_authorization=self.auth(owner_id=OTHER_OWNER)))

    def test_unwired_verifier_is_reported_before_unwired_store(self):
        seams = dataclasses.replace(self.seams, verifier=None, segment_store=None)
        self.rejection("authorization_verifier_unwired", seams=seams)

    def test_copy_failure_is_reported_before_the_deadline(self):
        request = self.request(goal=UncopyableGoal(), deadline=None)
        self.rejection("goal_copy_failed", request, expected_goal_type=UncopyableGoal)


class ExclusiveCopyTests(ContractCase):
    def test_owned_goal_is_an_independent_copy(self):
        goal = Goal()
        validated = self.validated(self.request(goal=goal))
        self.assertIsNot(validated.owned_goal, goal)
        self.assertEqual(validated.owned_goal.positions, goal.positions)
        self.assertIs(validated.goal, validated.owned_goal)

    def test_original_mutation_cannot_change_the_record(self):
        goal = Goal()
        validated = self.validated(self.request(goal=goal))
        recorded_hash = validated.record.payload_hash
        goal.positions.append(9.9)
        _, expected_hash = cc.canonical_goal_payload(Goal(), Goal)
        self.assertEqual(recorded_hash, expected_hash)
        self.assertEqual(validated.owned_goal.positions, [0.1, 0.2, 0.3])

    def test_store_mutation_of_the_caller_goal_cannot_change_the_record(self):
        goal = Goal()
        mutating = MutatingStore(goal)
        validated = self.validated(self.request(goal=goal), seams=dataclasses.replace(
            self.seams, segment_store=mutating))
        self.assertEqual(validated.owned_goal.positions, [0.1, 0.2, 0.3])
        self.assertEqual(goal.positions, [0.1, 0.2, 0.3, 42.0])
        _, expected_hash = cc.canonical_goal_payload(validated.owned_goal, Goal)
        self.assertEqual(validated.record.payload_hash, expected_hash)
        self.assertEqual(mutating.calls, 1)

    def test_copy_failure_is_rejected_before_any_seam_call(self):
        request = self.request(goal=UncopyableGoal())
        self.rejection("goal_copy_failed", request, expected_goal_type=UncopyableGoal)
        self.assertEqual(self.verifier.calls, [])


class HappyPathTests(ContractCase):
    def test_valid_request_records_intent_exactly_once(self):
        auth = self.auth()
        deadline = cc.Deadline(NOW + 500_000, SESSION)
        goal = Goal()
        request = cc.ControlledGoalRequest(parent_authorization=auth, segment_id="segment-1",
                                           goal=goal, deadline=deadline)
        validated = self.validated(request)
        self.assertIsInstance(validated, cc.ValidatedControlledGoal)
        self.assertEqual(self.store.calls, 1)
        self.assertEqual(len(self.store.records), 1)
        self.assertIs(self.store.records[0], validated.record)
        self.assertEqual(validated.goal_id, cc.derive_goal_id(PARENT, "segment-1"))
        self.assertRegex(validated.goal_id, r"\A[0-9a-f]{32}\Z")
        self.assertEqual(validated.segment_id, "segment-1")
        self.assertEqual(validated.parent_command_id, PARENT)
        self.assertIs(validated.deadline, deadline)
        self.assertIs(validated.owned_goal, validated.goal)
        self.assertIsNot(validated.owned_goal, goal)

    def test_record_fields_are_the_contract_fields(self):
        validated = self.validated()
        record = validated.record
        expected_fields = [
            "schema_version", "parent_command_id", "segment_id", "goal_id", "port_id",
            "endpoint_topic", "interface_type", "owner_id", "environment_generation",
            "binding_generation", "deadline_monotonic_ns", "deadline_session_id",
            "recorded_monotonic_ns", "payload_hash", "payload_hash_scheme",
            "goal_payload_type",
            # v2 appends three fields after the frozen sixteen
            "owner_generation", "task_id", "canonical_payload_json"]
        self.assertEqual([item.name for item in dataclasses.fields(cc.SegmentIntentRecord)],
                         expected_fields)
        self.assertEqual(list(record.to_dict()), expected_fields)
        self.assertEqual(record.schema_version, cc.SCHEMA_VERSION)
        self.assertEqual(record.parent_command_id, PARENT)
        self.assertEqual(record.segment_id, "segment-1")
        self.assertEqual(record.goal_id, validated.goal_id)
        self.assertEqual(record.port_id, "arm")
        self.assertEqual(record.endpoint_topic, ENDPOINT_TOPIC)
        self.assertEqual(record.interface_type, INTERFACE_TYPE)
        self.assertEqual(record.owner_id, OWNER)
        self.assertEqual(record.environment_generation, GENERATION)
        self.assertEqual(record.binding_generation, BINDING_GENERATION)
        self.assertEqual(record.deadline_monotonic_ns, NOW + 500_000)
        self.assertEqual(record.deadline_session_id, SESSION)
        self.assertEqual(record.recorded_monotonic_ns, NOW)
        self.assertEqual(record.payload_hash_scheme, "canonical-json-v1")
        self.assertEqual(record.goal_payload_type, f"{Goal.__module__}.{Goal.__qualname__}")
        self.assertRegex(record.payload_hash, r"\A[0-9a-f]{64}\Z")
        _, expected_hash = cc.canonical_goal_payload(Goal(), Goal)
        self.assertEqual(record.payload_hash, expected_hash)

    def test_equal_independent_goals_share_a_hash(self):
        first = self.validated(self.request(goal=Goal((0.4, 0.5)))).record.payload_hash
        second = self.validated(self.request(goal=Goal((0.4, 0.5)))).record.payload_hash
        self.assertEqual(first, second)

    def test_dict_round_trip_is_lossless(self):
        record = self.validated().record
        payload = record.to_dict()
        self.assertEqual(len(payload), 19)
        self.assertEqual(cc.SegmentIntentRecord.from_dict(payload), record)
        self.assertEqual(cc.SegmentIntentRecord.from_dict(json.loads(
            json.dumps(payload))), record)

    def test_from_dict_rejects_foreign_payloads(self):
        record = self.validated().record
        payload = record.to_dict()
        with self.assertRaises(ValueError):
            cc.SegmentIntentRecord.from_dict(dict(payload, schema_version="other"))
        with self.assertRaises(ValueError):
            cc.SegmentIntentRecord.from_dict(dict(payload, unexpected="field"))
        with self.assertRaises(ValueError):
            cc.SegmentIntentRecord.from_dict(dict(payload, payload_hash_scheme="identity"))
        with self.assertRaises(ValueError):
            cc.SegmentIntentRecord.from_dict(dict(payload, environment_generation=True))
        missing = dict(payload)
        del missing["binding_generation"]
        with self.assertRaises(ValueError):
            cc.SegmentIntentRecord.from_dict(missing)
        with self.assertRaises(TypeError):
            cc.SegmentIntentRecord.from_dict(["not", "a", "mapping"])

    def test_validated_goal_snapshot_is_evidence_only(self):
        snapshot = self.validated().snapshot()
        self.assertEqual(snapshot["goal_id"], cc.derive_goal_id(PARENT, "segment-1"))
        self.assertEqual(snapshot["record"]["segment_id"], "segment-1")
        self.assertEqual(snapshot["goal_type"], f"{Goal.__module__}.{Goal.__qualname__}")
        self.assertEqual(snapshot["goal_payload_type"], snapshot["goal_type"])
        self.assertIs(snapshot["already_recorded"], False)


class ControlledGoalRefTests(unittest.TestCase):
    def make_ref(self, operation):
        return cc.ControlledGoalRef(operation_id="operation-1", goal_id="a" * 32,
                                    segment_id="segment-1", parent_command_id=PARENT,
                                    operation=operation)

    def test_snapshot_delegates_and_never_claims_a_server_reply(self):
        operation = FakeOperation(accepted=None, result_status=None)
        snapshot = self.make_ref(operation).snapshot()
        self.assertEqual(snapshot["server_reply"], "none")
        self.assertIsNone(snapshot["accepted"])
        self.assertIs(snapshot["accepted_by_server"], False)
        self.assertEqual(snapshot["operation_id"], "operation-1")
        self.assertEqual(snapshot["goal_id"], "a" * 32)
        self.assertEqual(snapshot["segment_id"], "segment-1")
        self.assertEqual(snapshot["parent_command_id"], PARENT)
        self.assertIs(snapshot["already_recorded"], False)
        self.assertIs(snapshot["physical_stop_confirmed"], False)
        self.assertEqual(snapshot["state"], "queued")

    def test_server_reply_distinguishes_acceptance_from_rejection(self):
        accepted = self.make_ref(FakeOperation(accepted=True)).snapshot()
        self.assertEqual(accepted["server_reply"], "accepted")
        self.assertIs(accepted["accepted_by_server"], True)
        rejected = self.make_ref(FakeOperation(accepted=False)).snapshot()
        self.assertEqual(rejected["server_reply"], "rejected")
        self.assertIs(rejected["accepted_by_server"], False)

    def test_physical_stop_is_never_claimed(self):
        operation = FakeOperation(accepted=True)
        snapshot = self.make_ref(operation).snapshot()
        self.assertIs(operation.physical_stop_confirmed, True)
        self.assertIs(snapshot["physical_stop_confirmed"], False)

    def test_snapshot_keeps_operation_fields(self):
        operation = FakeOperation(accepted=True, state="running", result_status="succeeded",
                                  feedback_count=4, done=True)
        snapshot = self.make_ref(operation).snapshot()
        self.assertEqual(snapshot["state"], "running")
        self.assertEqual(snapshot["result_status"], "succeeded")
        self.assertEqual(snapshot["feedback_count"], 4)
        self.assertIs(snapshot["done"], True)
        self.assertIs(snapshot["already_recorded"], False)

    def test_reference_delegates_to_the_operation(self):
        operation = FakeOperation()
        ref = self.make_ref(operation)
        self.assertEqual(ref.result(timeout=5), ("result", 5))
        self.assertEqual(ref.take_feedback(), "feedback-1")
        self.assertIs(ref.cancel(), True)
        self.assertIs(operation.cancelled, True)
        self.assertEqual(operation.cancel_state, "cancelling")

    def test_reference_without_an_operation_refuses_to_delegate(self):
        ref = cc.ControlledGoalRef(operation_id="operation-1", goal_id="a" * 32,
                                   segment_id="segment-1", parent_command_id=PARENT)
        snapshot = ref.snapshot()
        self.assertEqual(snapshot["server_reply"], "none")
        self.assertIs(snapshot["accepted_by_server"], False)
        with self.assertRaises(RuntimeError):
            ref.result()
        with self.assertRaises(RuntimeError):
            ref.cancel()
        with self.assertRaises(RuntimeError):
            ref.take_feedback()

    def test_already_recorded_is_carried_through(self):
        ref = cc.ControlledGoalRef(operation_id="operation-1", goal_id="a" * 32,
                                   segment_id="segment-1", parent_command_id=PARENT,
                                   already_recorded=True, operation=FakeOperation())
        self.assertIs(ref.snapshot()["already_recorded"], True)


class SchemaTests(unittest.TestCase):
    def test_schema_version_is_a_non_empty_string(self):
        self.assertIsInstance(cc.SCHEMA_VERSION, str)
        self.assertTrue(cc.SCHEMA_VERSION)

    def test_payload_hash_scheme_is_fixed(self):
        self.assertEqual(cc.PAYLOAD_HASH_SCHEME, "canonical-json-v1")

    def test_seams_default_to_nothing_wired(self):
        seams = cc.CommandContractSeams()
        self.assertIsNone(seams.session_id)
        self.assertIsNone(seams.verifier)
        self.assertIsNone(seams.segment_store)
        self.assertTrue(callable(seams.clock_ns))
        self.assertIs(seams.clock_ns, cc.time.monotonic_ns)
        self.assertTrue(dataclasses.is_dataclass(cc.CommandContractSeams))

    def test_decision_shape(self):
        record = cc.SegmentIntentRecord(
            schema_version=cc.SCHEMA_VERSION, parent_command_id=PARENT,
            segment_id="segment-1", goal_id="a" * 32, port_id="arm",
            endpoint_topic=ENDPOINT_TOPIC, interface_type=INTERFACE_TYPE, owner_id=OWNER,
            environment_generation=GENERATION, binding_generation=BINDING_GENERATION,
            deadline_monotonic_ns=LATER, deadline_session_id=SESSION,
            recorded_monotonic_ns=NOW, payload_hash="d" * 64,
            goal_payload_type="tests.Goal", owner_generation=GENERATION, task_id=TASK_ID, canonical_payload_json="{}")
        decision = cc.SegmentIntentDecision("created", record)
        self.assertEqual(decision.outcome, "created")
        self.assertIs(decision.record, record)
        self.assertEqual(decision.reason, "")


if __name__ == "__main__":
    unittest.main()
