"""B03 step 2: the authorization carries the facade/port scope, and ports stay closed.

The step-1 authorization named the plugin owner and the resources but said nothing
about *which facade instance* or *which bound port* it was issued for, so a copied
authorization could be replayed on another facade. Step 2 adds the facade/port facts,
content-addresses every field, and adds the controlled-port declaration policy.

TEST-DOUBLE ONLY: the verifier and the store below never touch a ledger or a database.
Nothing here proves that a real parent authorization was issued or verified.
"""
from __future__ import annotations
from tests.segment_test_helpers import completed

import dataclasses
import inspect
import unittest
from types import SimpleNamespace

from astrbot_ex.core.actions.models import measure_json_budget
from astrbot_ex.core.environments import command_contract as cc
from astrbot_ex.core.environments.contracts import parse_ports

PARENT = "0123456789abcdef0123456789abcdef"
OWNER = "fedcba9876543210fedcba9876543210"
OTHER_OWNER = "00112233445566778899aabbccddeeff"
FACADE = "facade-aaaaaaaaaaaaaaaaaaaaaaaaaaaa"
OTHER_FACADE = "facade-bbbbbbbbbbbbbbbbbbbbbbbbbbbb"
PORT = "arm"
OTHER_PORT = "base"
ENDPOINT_TOPIC = "/arm_controller/joint_trajectory"
INTERFACE_TYPE = "control_msgs/action/FollowJointTrajectory"
BINDING_GENERATION = 7
OTHER_BINDING_GENERATION = 8
SESSION = "session-alpha"
OTHER_SESSION = "session-beta"
GENERATION = 3
NOW = 1_000_000_000_000
LATER = NOW + 10 ** 9

ACTION_PORT = {
    "id": "arm",
    "direction": "action",
    "message_types": ["control_msgs/action/FollowJointTrajectory"],
}
SUBSCRIBE_PORT = {
    "id": "camera",
    "direction": "subscribe",
    "message_types": ["sensor_msgs/msg/Image"],
}
PUBLISH_PORT = {
    "id": "status",
    "direction": "publish",
    "message_types": ["std_msgs/msg/String"],
}
SERVICE_PORT = {
    "id": "stop",
    "direction": "service",
    "message_types": ["std_srvs/srv/Trigger"],
}


class Goal:
    """Stand-in for a rosidl Goal: valid for isinstance, expanded from __dict__."""

    def __init__(self, positions=(0.1, 0.2, 0.3)):
        self.positions = list(positions)


class RecordingVerifier:
    """Test double: records every keyword it is handed, then answers as told."""

    def __init__(self, verified=True, reason=""):
        self.verified = verified
        self.reason = reason
        self.calls = []

    def verify(self, authorization, **keywords):
        self.calls.append(dict(keywords, authorization=authorization))
        return cc.VerificationDecision(self.verified, self.reason)


class Store:
    """Test double: records the intent once and answers ``created``."""

    def __init__(self):
        self.records = []

    def record_intent(self, record):
        self.records.append(record)
        return completed(cc.SegmentIntentDecision("created", record))


def full_authorization_fields(**overrides):
    """Every minting field, so a test only has to name the one it changes."""
    fields = dict(
        parent_command_id=PARENT,
        owner_id=OWNER,
        generation=GENERATION,
        task_id="task-1",
        facade_owner_id=FACADE,
        port_id=PORT,
        endpoint_topic=ENDPOINT_TOPIC,
        interface_type=INTERFACE_TYPE,
        environment_generation=9,
        binding_generation=BINDING_GENERATION,
        resources=("arm",),
        expires_monotonic_ns=LATER,
        session_id=SESSION,
    )
    fields.update(overrides)
    return fields


class Step2Case(unittest.TestCase):
    def setUp(self):
        self.verifier = RecordingVerifier()
        self.store = Store()
        self.seams = cc.CommandContractSeams(session_id=SESSION, verifier=self.verifier,
                                             segment_store=self.store, clock_ns=lambda: NOW)

    def auth(self, **overrides):
        return cc._issue_for_framework(**full_authorization_fields(**overrides))

    def request(self, **overrides):
        fields = dict(parent_authorization=self.auth(), segment_id="segment-1",
                      goal=Goal(), deadline=cc.Deadline(NOW + 500_000, SESSION))
        fields.update(overrides)
        return cc.ControlledGoalRequest(**fields)

    def validated(self, request=None, *, port_id=PORT, facade_owner_id=FACADE,
                  generation=9, endpoint_topic=ENDPOINT_TOPIC,
                  interface_type=INTERFACE_TYPE,
                  binding_generation=BINDING_GENERATION, seams=None):
        return cc.validate_controlled_goal(
            self.request() if request is None else request,
            port_id=port_id, facade_owner_id=facade_owner_id, generation=generation,
            expected_goal_type=Goal, seams=self.seams if seams is None else seams,
            endpoint_topic=endpoint_topic, interface_type=interface_type,
            binding_generation=binding_generation)

    def rejection(self, code, request=None, **options):
        with self.assertRaises(cc.CommandContractError) as caught:
            self.validated(request, **options)
        self.assertEqual(caught.exception.code, code, str(caught.exception))
        return caught.exception


class AuthorizationShapeTests(Step2Case):
    def test_the_fields_are_exactly_the_frozen_design_in_order(self):
        expected = ["authorization_id", "parent_command_id", "owner_id", "generation", "task_id",
                    "facade_owner_id", "port_id", "endpoint_topic", "interface_type",
                    "environment_generation", "binding_generation", "resources",
                    "expires_monotonic_ns", "session_id", "_minted"]
        self.assertEqual([item.name for item in dataclasses.fields(cc.ParentAuthorization)],
                         expected)

    def test_only_the_seal_has_a_default_so_every_field_is_required(self):
        required = [item.name for item in dataclasses.fields(cc.ParentAuthorization)
                    if item.default is dataclasses.MISSING
                    and item.default_factory is dataclasses.MISSING]
        self.assertEqual(len(required), 14)
        self.assertNotIn("_minted", required)

    def test_a_minted_authorization_carries_all_fourteen_fields(self):
        auth = self.auth()
        self.assertEqual(auth.parent_command_id, PARENT)
        self.assertEqual(auth.owner_id, OWNER)
        self.assertEqual(auth.generation, GENERATION)
        self.assertEqual(auth.facade_owner_id, FACADE)
        self.assertEqual(auth.port_id, PORT)
        self.assertEqual(auth.endpoint_topic, ENDPOINT_TOPIC)
        self.assertEqual(auth.interface_type, INTERFACE_TYPE)
        self.assertEqual(auth.environment_generation, 9)
        self.assertEqual(auth.binding_generation, BINDING_GENERATION)
        self.assertEqual(auth.resources, ("arm",))
        self.assertEqual(auth.expires_monotonic_ns, LATER)
        self.assertEqual(auth.session_id, SESSION)
        self.assertRegex(auth.authorization_id, r"\A[0-9a-f]{32}\Z")
        self.assertIsNot(auth._minted, None)
        self.assertTrue(cc._sealed_authorization(auth))

    def test_the_authorization_is_read_only(self):
        auth = self.auth()
        with self.assertRaises(dataclasses.FrozenInstanceError):
            auth.port_id = OTHER_PORT


class AuthorizationTamperTests(Step2Case):
    """R5: replacement of any single field breaks the content address."""

    TAMPERED = {
        "parent_command_id": "b" * 32,
        "owner_id": OTHER_OWNER,
        "generation": GENERATION + 1,
        "facade_owner_id": OTHER_FACADE,
        "port_id": OTHER_PORT,
        "endpoint_topic": "/other/topic",
        "interface_type": "std_msgs/msg/String",
        "environment_generation": 10,
        "binding_generation": OTHER_BINDING_GENERATION,
        "resources": ("arm", "base"),
        "expires_monotonic_ns": LATER + 1,
        "session_id": OTHER_SESSION,
    }

    def test_every_field_is_coverd_by_the_content_address(self):
        auth = self.auth()
        for field_name, replacement in self.TAMPERED.items():
            with self.subTest(field=field_name):
                # ``replace`` keeps the copied id, so the copy now contradicts its own
                # content address: that is exactly what the seal check catches.
                tampered = dataclasses.replace(auth, **{field_name: replacement})
                self.assertEqual(tampered.authorization_id, auth.authorization_id)
                self.assertEqual(tampered._minted, auth._minted)
                self.assertNotEqual(
                    cc._derive_authorization_id(
                        tampered.parent_command_id, tampered.owner_id,
                        tampered.generation, tampered.task_id, tampered.facade_owner_id, tampered.port_id,
                        tampered.endpoint_topic, tampered.interface_type,
                        tampered.environment_generation, tampered.binding_generation,
                        tampered.resources, tampered.expires_monotonic_ns,
                        tampered.session_id),
                    tampered.authorization_id,
                    f"replacing {field_name} must move the content address")
                self.assertFalse(cc._sealed_authorization(tampered),
                                 f"replacing {field_name} must break the seal")

    def test_each_tampered_authorization_is_rejected_by_validation(self):
        auth = self.auth()
        for field_name, replacement in self.TAMPERED.items():
            with self.subTest(field=field_name):
                tampered = dataclasses.replace(auth, **{field_name: replacement})
                self.rejection("invalid_parent_authorization",
                               self.request(parent_authorization=tampered))

    def test_the_scoped_fields_are_rejected_even_though_they_match_this_request(self):
        # Replacing facade_owner_id/port_id/endpoint_topic/interface_type with values
        # that *this* call would accept still fails, because the address moved.
        auth = self.auth()
        for field_name in ("facade_owner_id", "port_id", "endpoint_topic",
                           "interface_type", "environment_generation",
                           "binding_generation"):
            with self.subTest(field=field_name):
                tampered = dataclasses.replace(auth, **{field_name: self.TAMPERED[field_name]})
                self.rejection("invalid_parent_authorization",
                               self.request(parent_authorization=tampered))

    def test_a_recomputed_address_beats_the_module_seal_but_not_the_issuer(self):
        # HONEST BOUNDARY: ``dataclasses.replace`` copies the private seal, so a caller
        # who *also* recomputes the content address produces a self-consistent forgery
        # that the module-local seal cannot tell apart. That is exactly why step 2 adds
        # the issuer's ``_issued`` registry keyed on object identity: the real verifier
        # rejects an object it never issued (C's ``authorization_unregistered``).
        # A alone must not pretend it can close this; the test records the boundary.
        auth = self.auth()
        forged_id = cc._derive_authorization_id(
            PARENT, OWNER, GENERATION, "task-1", OTHER_FACADE, PORT, ENDPOINT_TOPIC,
            INTERFACE_TYPE, 9, BINDING_GENERATION, ("arm",), LATER, SESSION)
        tampered = dataclasses.replace(auth, facade_owner_id=OTHER_FACADE,
                                       authorization_id=forged_id)
        self.assertTrue(cc._sealed_authorization(tampered))
        self.assertIsNot(tampered, auth)  # identity is what the registry checks

    def test_the_derivation_covers_the_whole_field_set(self):
        # A direct check that the digest function's own signature is complete.
        parameters = list(inspect.signature(cc._derive_authorization_id).parameters)
        expected = [name for name in cc._AUTHORIZATION_MATERIAL_FIELDS]
        self.assertEqual(parameters, expected)


class AuthorizationConstructionTests(Step2Case):
    def test_direct_construction_is_not_trusted(self):
        fields = full_authorization_fields()
        forged = cc.ParentAuthorization(
            authorization_id=PARENT,
            parent_command_id=fields["parent_command_id"], owner_id=fields["owner_id"],
            generation=fields["generation"], facade_owner_id=fields["facade_owner_id"],
            port_id=fields["port_id"], endpoint_topic=fields["endpoint_topic"],
            interface_type=fields["interface_type"],
            environment_generation=fields["environment_generation"],
            binding_generation=fields["binding_generation"],
            resources=fields["resources"],
            expires_monotonic_ns=fields["expires_monotonic_ns"],
            session_id=fields["session_id"], task_id="task-1")
        self.assertFalse(cc._sealed_authorization(forged))
        self.rejection("invalid_parent_authorization",
                       self.request(parent_authorization=forged))

    def test_non_authorization_values_are_rejected(self):
        fields = full_authorization_fields()
        values = ([dict(fields)], True, False, "authorization", 1, 1.5,
                  SimpleNamespace(**fields), object())
        for value in values:
            with self.subTest(value=type(value).__name__):
                self.rejection("invalid_parent_authorization",
                               self.request(parent_authorization=value))

    def test_the_public_issuer_needs_the_framework_token(self):
        with self.assertRaises(cc.CommandContractError) as caught:
            cc.issue_trusted_parent_authorization(**full_authorization_fields())
        self.assertEqual(caught.exception.code, "invalid_parent_authorization")
        for token in (True, 1, "trusted", object()):
            with self.subTest(token=token):
                with self.assertRaises(cc.CommandContractError) as caught:
                    cc.issue_trusted_parent_authorization(
                        **full_authorization_fields(), _issuer=token)
                self.assertEqual(caught.exception.code, "invalid_parent_authorization")

    def test_the_public_issuer_mints_with_the_framework_token(self):
        auth = cc.issue_trusted_parent_authorization(
            **full_authorization_fields(), _issuer=cc._TRUSTED_ISSUER)
        self.assertIsInstance(auth, cc.ParentAuthorization)
        self.assertTrue(cc._sealed_authorization(auth))
        self.assertEqual(auth.facade_owner_id, FACADE)

    def test_invalid_minting_fields_are_rejected(self):
        invalid = (
            dict(parent_command_id=""),
            dict(owner_id=""),
            dict(generation=-1),
            dict(generation=True),
            dict(facade_owner_id=""),
            dict(facade_owner_id=None),
            dict(port_id=""),
            dict(port_id=7),
            dict(endpoint_topic=""),
            dict(interface_type=""),
            dict(environment_generation=-1),
            dict(environment_generation=True),
            dict(binding_generation=-1),
            dict(expires_monotonic_ns=True),
            dict(resources="arm"),
            dict(resources=()),
            dict(resources=("arm", 3)),
            dict(session_id=""),
        )
        for overrides in invalid:
            with self.subTest(overrides=overrides):
                with self.assertRaises(cc.CommandContractError) as caught:
                    self.auth(**overrides)
                self.assertEqual(caught.exception.code, "invalid_parent_authorization")


class ScopeTests(Step2Case):
    """Step 10: facade scope and environment generation only; never the plugin owner."""

    def test_a_different_facade_owner_is_a_scope_mismatch(self):
        rejection = self.rejection("authorization_scope_mismatch",
                                   self.request(),
                                   facade_owner_id=OTHER_FACADE)
        self.assertEqual(rejection.field_name, "facade_owner_id")

    def test_a_different_environment_generation_is_a_scope_mismatch(self):
        rejection = self.rejection("authorization_scope_mismatch", self.request(),
                                   generation=10)
        self.assertEqual(rejection.field_name, "environment_generation")

    def test_a_boolean_generation_never_matches(self):
        self.rejection("authorization_scope_mismatch", self.request(), generation=True)

    def test_the_plugin_owner_no_longer_stands_in_for_the_facade(self):
        # The authorization's plugin owner differs from the facade name, but the
        # authorization's own facade field matches this call: step 10 must not reject.
        auth = self.auth(owner_id=OWNER)
        self.assertNotEqual(auth.owner_id, FACADE)
        validated = self.validated(self.request(parent_authorization=auth),
                                   facade_owner_id=FACADE)
        self.assertEqual(validated.parent_command_id, PARENT)

    def test_a_facade_shaped_plugin_owner_does_not_satisfy_the_facade_check(self):
        # The step-1 code compared authorization.owner_id with the facade id. An
        # authorization whose *owner_id* is the facade id but whose facade field is
        # another instance must now be refused.
        auth = self.auth(owner_id=FACADE, facade_owner_id=OTHER_FACADE)
        self.rejection("authorization_scope_mismatch", self.request(parent_authorization=auth),
                       facade_owner_id=FACADE)


class VerifierKeywordTests(Step2Case):
    def test_the_verifier_receives_every_binding_keyword(self):
        self.validated()
        self.assertEqual(len(self.verifier.calls), 1)
        call = self.verifier.calls[0]
        self.assertEqual(call["port_id"], PORT)
        self.assertEqual(call["facade_owner_id"], FACADE)
        self.assertEqual(call["generation"], 9)
        self.assertEqual(call["endpoint_topic"], ENDPOINT_TOPIC)
        self.assertEqual(call["interface_type"], INTERFACE_TYPE)
        self.assertEqual(call["binding_generation"], BINDING_GENERATION)
        self.assertEqual(call["now_monotonic_ns"], NOW)
        self.assertEqual(set(call), {"port_id", "facade_owner_id", "generation",
                                     "endpoint_topic", "interface_type",
                                     "binding_generation", "now_monotonic_ns",
                                     "authorization"})

    def test_the_verifier_gets_the_observed_binding_not_the_authorized_one(self):
        # A mismatch between observed and authorized binding is the verifier's call to
        # make (step 11), so it must receive what the port actually reports.
        self.validated(endpoint_topic="/other/topic", binding_generation=OTHER_BINDING_GENERATION)
        call = self.verifier.calls[0]
        self.assertEqual(call["endpoint_topic"], "/other/topic")
        self.assertEqual(call["binding_generation"], OTHER_BINDING_GENERATION)
        self.assertEqual(call["authorization"].endpoint_topic, ENDPOINT_TOPIC)

    def test_a_verifier_receiving_only_the_step1_keywords_fails_closed(self):
        class Step1Verifier:
            def verify(self, authorization, *, port_id, facade_owner_id, generation,
                       now_monotonic_ns):
                return cc.VerificationDecision(True)

        seams = dataclasses.replace(self.seams, verifier=Step1Verifier())
        rejection = self.rejection("authorization_not_verified", seams=seams)
        self.assertIn("TypeError", rejection.detail)


class ValidatedGoalAuthorizationTests(Step2Case):
    def test_the_validated_goal_carries_the_authorization(self):
        auth = self.auth()
        validated = self.validated(self.request(parent_authorization=auth))
        self.assertIs(validated.authorization, auth)

    def test_the_authorization_field_is_the_last_and_optional(self):
        names = [item.name for item in dataclasses.fields(cc.ValidatedControlledGoal)]
        self.assertEqual(names[-1], "authorization")
        self.assertIsNone(dataclasses.fields(cc.ValidatedControlledGoal)[-1].default)
        self.assertIsNone(cc.ValidatedControlledGoal(
            goal_id="a" * 32, segment_id="s", parent_command_id=PARENT,
            record=SimpleNamespace()).authorization)


class SeamCompatibilityTests(unittest.TestCase):
    def test_positional_seams_keep_working(self):
        verifier, store = RecordingVerifier(), Store()
        clock = lambda: NOW
        seams = cc.CommandContractSeams("session-alpha", verifier, store, clock)
        self.assertEqual(seams.session_id, "session-alpha")
        self.assertIs(seams.verifier, verifier)
        self.assertIs(seams.segment_store, store)
        self.assertIs(seams.clock_ns, clock)
        self.assertIsNone(seams.send_guard)

    def test_the_send_guard_is_the_last_seam_field_with_a_default(self):
        names = [item.name for item in dataclasses.fields(cc.CommandContractSeams)]
        self.assertEqual(names[4], "send_guard")
        self.assertEqual(names[-1], "segment_store_timeout")
        self.assertIsNone(cc.CommandContractSeams().send_guard)

    def test_an_injected_send_guard_is_kept(self):
        guard = SimpleNamespace(permit_send=lambda facts: cc.VerificationDecision(True))
        seams = cc.CommandContractSeams("s", None, None, lambda: NOW, guard)
        self.assertIs(seams.send_guard, guard)


class SendGuardContractTests(Step2Case):
    def test_port_facts_are_the_frozen_shape(self):
        expected = ["port_id", "facade_owner_id", "endpoint_topic", "interface_type",
                    "environment_generation", "binding_generation", "controlled_actions"]
        self.assertEqual([item.name for item in dataclasses.fields(cc.PortFacts)], expected)

    def test_controlled_send_facts_are_the_frozen_shape(self):
        expected = ["authorization", "port_id", "facade_owner_id", "endpoint_topic",
                    "interface_type", "environment_generation", "binding_generation",
                    "deadline_monotonic_ns", "deadline_session_id"]
        self.assertEqual([item.name for item in dataclasses.fields(cc.ControlledSendFacts)],
                         expected)

    def test_controlled_send_facts_carry_no_caller_supplied_clock(self):
        # v2: ``now`` must come from the guard's own clock, never from the caller.
        self.assertNotIn("now_monotonic_ns",
                         [item.name for item in dataclasses.fields(cc.ControlledSendFacts)])

    def test_constructing_the_facts_with_a_stale_now_keyword_is_refused(self):
        with self.assertRaises(TypeError):
            cc.ControlledSendFacts(
                authorization=self.auth(), port_id=PORT, facade_owner_id=FACADE,
                endpoint_topic=ENDPOINT_TOPIC, interface_type=INTERFACE_TYPE,
                environment_generation=9, binding_generation=BINDING_GENERATION,
                deadline_monotonic_ns=NOW + 500_000, deadline_session_id=SESSION,
                now_monotonic_ns=NOW)

    def test_send_facts_hold_the_authorization_and_the_observed_binding(self):
        auth = self.auth()
        facts = cc.ControlledSendFacts(
            authorization=auth, port_id=OTHER_PORT, facade_owner_id=OTHER_FACADE,
            endpoint_topic="/other/topic", interface_type="std_msgs/msg/String",
            environment_generation=11, binding_generation=12,
            deadline_monotonic_ns=NOW + 500_000, deadline_session_id=OTHER_SESSION)
        self.assertIs(facts.authorization, auth)
        self.assertEqual((facts.port_id, facts.facade_owner_id), (OTHER_PORT, OTHER_FACADE))
        self.assertEqual((facts.environment_generation, facts.binding_generation), (11, 12))
        self.assertEqual(facts.deadline_monotonic_ns, NOW + 500_000)
        self.assertEqual(facts.deadline_session_id, OTHER_SESSION)

    def test_ports_facts_keep_the_declared_action_pairs(self):
        facts = cc.PortFacts(
            port_id=PORT, facade_owner_id=FACADE, endpoint_topic=ENDPOINT_TOPIC,
            interface_type=INTERFACE_TYPE, environment_generation=9,
            binding_generation=BINDING_GENERATION,
            controlled_actions=(("adapter.base_raw.v1", ("fixture_arm.arm_base",)),))
        self.assertEqual(facts.controlled_actions,
                         (("adapter.base_raw.v1", ("fixture_arm.arm_base",)),))

    def test_the_send_guard_protocol_owns_the_send(self):
        # v2: the guard must perform the send inside its own critical section, so the
        # protocol exposes ``execute_send(facts, send)`` and no longer ``permit_send``.
        self.assertEqual(list(inspect.signature(cc.SendGuard.execute_send).parameters),
                         ["self", "facts", "send"])
        self.assertFalse(hasattr(cc.SendGuard, "permit_send"))

    def test_step2_error_codes_are_in_the_closed_set(self):
        codes = ("authorization_scope_mismatch", "authorization_parent_not_live",
                 "authorization_resource_mismatch", "controlled_port_unauthorized",
                 "controlled_action_undeclared", "controlled_legacy_bypass",
                 "send_permit_unwired", "send_permit_revoked",
                 "authorization_unregistered", "segment_deadline_expired")
        for code in codes:
            with self.subTest(code=code):
                self.assertEqual(cc.CommandContractError(code).code, code)

    def test_unknown_codes_are_still_refused(self):
        with self.assertRaises(ValueError):
            cc.CommandContractError("authorization_magic")


class SendPermitRejectedTests(unittest.TestCase):
    def test_it_is_an_exception_with_a_readable_code_and_reason(self):
        rejection = cc.SendPermitRejected("send_permit_revoked", "the parent was cancelled")
        self.assertIsInstance(rejection, Exception)
        self.assertEqual(rejection.code, "send_permit_revoked")
        self.assertEqual(rejection.reason, "the parent was cancelled")
        self.assertIn("send_permit_revoked", str(rejection))
        self.assertIn("the parent was cancelled", str(rejection))

    def test_the_reason_defaults_to_empty(self):
        rejection = cc.SendPermitRejected("send_permit_unwired")
        self.assertEqual((rejection.code, rejection.reason), ("send_permit_unwired", ""))
        self.assertEqual(str(rejection), "send_permit_unwired")

    def test_it_survives_a_raise_and_catch_round_trip(self):
        with self.assertRaises(cc.SendPermitRejected) as caught:
            raise cc.SendPermitRejected("authorization_unregistered", "no issue record")
        self.assertEqual(caught.exception.code, "authorization_unregistered")

    def test_it_is_exported(self):
        self.assertIn("SendPermitRejected", cc.__all__)
        for name in cc.__all__:
            with self.subTest(name=name):
                self.assertTrue(hasattr(cc, name), f"{name} is in __all__ but not defined")
        self.assertTrue(issubclass(cc.SendPermitRejected, Exception))


class ControlledPortPolicyTests(unittest.TestCase):
    def parse(self, port):
        return parse_ports({"ports": [port]})[0]["controlled"]

    def declared(self, **policy):
        return {**ACTION_PORT, "controlled": policy}

    def test_an_absent_declaration_normalises_to_disabled_and_empty(self):
        for port in (ACTION_PORT, SUBSCRIBE_PORT, PUBLISH_PORT, SERVICE_PORT):
            with self.subTest(direction=port["direction"]):
                self.assertEqual(self.parse(port), {"enabled": False, "actions": {}})

    def test_every_direction_is_idempotent_under_a_second_parse(self):
        # ``parse_ports`` writes the normalised policy field on every port and the real
        # load path re-parses: manifest -> PluginManifest.ros2_ports -> PluginRosFacade.
        # A second parse must therefore accept the first parse's own output on every
        # direction, including the empty placeholder on non-action ports.
        for port in (ACTION_PORT, SUBSCRIBE_PORT, PUBLISH_PORT, SERVICE_PORT):
            with self.subTest(direction=port["direction"]):
                once = parse_ports({"ports": [port]})
                twice = parse_ports({"ports": once})
                self.assertEqual(once[0]["controlled"], twice[0]["controlled"])

    def test_the_empty_placeholder_is_the_only_policy_a_non_action_port_may_carry(self):
        for port in (SUBSCRIBE_PORT, PUBLISH_PORT, SERVICE_PORT):
            with self.subTest(direction=port["direction"]):
                self.assertEqual(self.parse({**port, "controlled": {
                    "enabled": False, "actions": {}}}), {"enabled": False, "actions": {}})
                self.assert_policy_error({**port, "controlled": {
                    "enabled": False, "actions": {"a.b": ("r",)}}}, port["id"], "action")

    def test_an_explicit_null_is_refused_on_every_direction(self):
        # "No controlled field" keeps the legacy port behaviour. An explicit
        # ``controlled: null`` is a supplied value that must be an object, so it is
        # refused instead of being silently downgraded to an uncontrolled port.
        for port in (ACTION_PORT, SUBSCRIBE_PORT, PUBLISH_PORT, SERVICE_PORT):
            with self.subTest(direction=port["direction"]):
                self.assert_policy_error({**port, "controlled": None}, port["id"])

    def test_absent_and_explicit_null_are_not_the_same_declaration(self):
        self.assertEqual(self.parse(ACTION_PORT)["enabled"], False)
        with self.assertRaises(ValueError):
            self.parse({**ACTION_PORT, "controlled": None})

    def test_a_legal_declaration_normalises_to_a_lookup_table(self):
        policy = self.parse(self.declared(
            enabled=True,
            actions=[{"action_id": "adapter.base_raw.v1",
                      "resources": ["fixture_arm.arm_base", "fixture_arm.arm_tool"]},
                     {"action_id": "adapter.home.v1", "resources": ["fixture_arm.arm_base"]}]))
        self.assertIs(policy["enabled"], True)
        self.assertEqual(policy["actions"],
                         {"adapter.base_raw.v1": ["fixture_arm.arm_base", "fixture_arm.arm_tool"],
                          "adapter.home.v1": ["fixture_arm.arm_base"]})

    def test_an_enabled_port_may_grant_no_actions(self):
        policy = self.parse(self.declared(enabled=True, actions=[]))
        self.assertEqual(policy, {"enabled": True, "actions": {}})

    def test_a_disabled_port_may_still_declare_actions(self):
        policy = self.parse(self.declared(
            enabled=False, actions=[{"action_id": "a.b", "resources": ["r"]}]))
        self.assertEqual(policy, {"enabled": False, "actions": {"a.b": ["r"]}})

    def test_action_ids_accept_the_documented_character_set(self):
        action_id = "A0.z_1:-x" + "9" * 119
        self.assertEqual(len(action_id), 128)
        self.assertEqual(self.parse(self.declared(
            enabled=True, actions=[{"action_id": action_id, "resources": ["r"]}]))
            ["actions"][action_id], ["r"])

    def assert_policy_error(self, port, *fragments):
        with self.assertRaises(ValueError) as caught:
            self.parse(port)
        message = str(caught.exception)
        for fragment in fragments:
            self.assertIn(fragment, message)

    def test_non_action_ports_cannot_be_controlled(self):
        for port in (SUBSCRIBE_PORT, PUBLISH_PORT, SERVICE_PORT):
            with self.subTest(direction=port["direction"]):
                self.assert_policy_error({**port, "controlled": {"enabled": True,
                                                                 "actions": []}},
                                         port["id"], "action")

    def test_the_object_must_be_a_mapping(self):
        for value in (True, "enabled", [], 1):
            with self.subTest(value=value):
                self.assert_policy_error({**ACTION_PORT, "controlled": value})

    def test_the_key_set_must_be_exactly_enabled_and_actions(self):
        for policy in ({"enabled": True}, {"actions": []},
                       {"enabled": True, "actions": [], "extra": 1},
                       {"enabled": True, "actions": [], "resources": ["r"]}):
            with self.subTest(policy=policy):
                self.assert_policy_error(self.declared(**policy), "arm")

    def test_enabled_must_be_a_strict_boolean(self):
        for value in (1, 0, "true", "false", None, [], {}):
            with self.subTest(value=value):
                self.assert_policy_error(self.declared(enabled=value, actions=[]), "arm")

    def test_actions_must_be_an_array_or_the_normalised_table(self):
        for value in (None, True, "actions", 7, {"a.b": "r"}, {"a.b": []},
                      {"a.b": [7]}, {7: ["r"]}):
            with self.subTest(value=value):
                self.assert_policy_error(self.declared(enabled=True, actions=value), "arm")

    def test_parse_ports_is_idempotent_for_a_controlled_port(self):
        # The real load path parses the manifest and then parses the stored ports
        # again in PluginRosFacade. Re-parsing our own output must not fail.
        parsed = parse_ports({"ports": [self.declared(
            enabled=True,
            actions=[{"action_id": "adapter.base_raw.v1",
                      "resources": ["fixture_arm.arm_base", "fixture_arm.arm_tool"]}])]})
        first = parsed[0]["controlled"]
        second = parse_ports({"ports": parsed})[0]["controlled"]
        self.assertEqual(first, second)
        self.assertEqual(second, {"enabled": True,
                                  "actions": {"adapter.base_raw.v1":
                                              ["fixture_arm.arm_base", "fixture_arm.arm_tool"]}})
        # The normalised declaration must survive bounded-JSON validation: it travels
        # into the plugin manifest, so a tuple here would make every controlled port
        # unloadable with ``invalid_type``.
        self.assertIsNone(measure_json_budget(parsed))

    def test_each_action_entry_must_be_an_object_with_exactly_two_keys(self):
        entries = (True, "a.b", ["a.b"], {},
                   {"action_id": "a.b"},
                   {"resources": ["r"]},
                   {"action_id": "a.b", "resources": ["r"], "extra": 1})
        for entry in entries:
            with self.subTest(entry=entry):
                self.assert_policy_error(self.declared(enabled=True, actions=[entry]), "arm")

    def test_action_ids_must_be_well_formed(self):
        for action_id in ("", " leading", ".dot", "-dash", ":colon", "a b", "a/b",
                          "a" * 129, 7, True, None):
            with self.subTest(action_id=action_id):
                self.assert_policy_error(self.declared(
                    enabled=True, actions=[{"action_id": action_id, "resources": ["r"]}]),
                    "arm")

    def test_action_ids_must_be_unique_within_a_port(self):
        duplicate = [{"action_id": "a.b", "resources": ["r"]},
                     {"action_id": "a.b", "resources": ["s"]}]
        self.assert_policy_error(self.declared(enabled=True, actions=duplicate),
                                 "arm", "a.b")

    def test_resources_must_be_a_nonempty_unique_string_list(self):
        value_sets = ([], None, "r", {"r": 1}, [""], ["r", ""], [7], [True],
                      ["r", "r"], [None], ["x" * 129])
        for resources in value_sets:
            with self.subTest(resources=resources):
                self.assert_policy_error(self.declared(
                    enabled=True, actions=[{"action_id": "a.b", "resources": resources}]),
                    "arm")

    def test_resource_list_boundaries_are_accepted(self):
        one = self.parse(self.declared(
            enabled=True, actions=[{"action_id": "a.b", "resources": ["x" * 128]}]))
        self.assertEqual(one["actions"]["a.b"], ["x" * 128])
        many = [f"r{index}" for index in range(256)]
        parsed = self.parse(self.declared(
            enabled=True, actions=[{"action_id": "a.b", "resources": many}]))
        self.assertEqual(len(parsed["actions"]["a.b"]), 256)

    def test_more_than_256_resources_are_refused(self):
        self.assert_policy_error(self.declared(
            enabled=True,
            actions=[{"action_id": "a.b",
                      "resources": [f"r{index}" for index in range(257)]}]), "arm")

    def test_controlled_never_grants_any_other_port_implicitly(self):
        parsed = parse_ports({"ports": [
            {**ACTION_PORT,
             "controlled": {"enabled": True,
                            "actions": [{"action_id": "a.b", "resources": ["r"]}]}},
            {"id": "base", "direction": "action",
             "message_types": ["control_msgs/action/FollowJointTrajectory"]},
        ]})
        self.assertEqual(parsed[0]["controlled"]["actions"]["a.b"], ["r"])
        self.assertEqual(parsed[1]["controlled"], {"enabled": False, "actions": {}})

    def test_an_unknown_port_field_is_still_kept_as_before(self):
        # parse_ports is not a whitelist; the step-2 check is additive only.
        port = parse_ports({"ports": [{**ACTION_PORT, "custom_field": {"x": 1}}]})[0]
        self.assertEqual(port["custom_field"], {"x": 1})
        self.assertEqual(port["controlled"], {"enabled": False, "actions": {}})

    def test_bindings_do_not_gain_a_controlled_field(self):
        from astrbot_ex.core.environments.contracts import normalize_bindings
        parsed = parse_ports({"ports": [
            {**ACTION_PORT,
             "controlled": {"enabled": True,
                            "actions": [{"action_id": "a.b", "resources": ["r"]}]}}]})
        self.assertEqual(set(normalize_bindings(parsed)["arm"]),
                         {"enabled", "topic", "message_type", "qos"})
        with self.assertRaises(ValueError):
            normalize_bindings(parsed, {"arm": {"controlled": {"enabled": True}}})


if __name__ == "__main__":
    unittest.main()
