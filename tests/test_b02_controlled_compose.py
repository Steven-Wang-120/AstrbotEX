"""B03 step 2: real parent-authorization issuance, send guarding and composition wiring.

This is the composition-level end-to-end test. Unlike ``test_controlled_goal_entry``,
the authorization, the verifier and the send guard here are the real framework objects:

* a **real** ``ActionLedger`` on a temporary SQLite database,
* a **real** ``ActionDispatcher`` with its real gate/context/epoch/live table,
* a **real** ``ActionService`` and a **real** ``PluginRegistry``/``PluginActor``,
* a **real** ``LocalPluginManager`` and **real** ``EnvironmentManager``,
* a **real** ``PluginRosFacade`` whose action port is bound by a **deterministic fake
  ActionServer** (``CommandAdapter``/``NativeAction``/``NativeService``).

The only test double on the send path is the **segment intent store**, and it lives
only inside this test: the product composition layer keeps ``segment_store=None``, so
the formal entry still refuses to send anything (proved by
``test_real_composition_layer_still_refuses_without_a_segment_store``). Nothing here
claims physical motion, a real ROS controller or a working persistence layer.
"""
from __future__ import annotations
from tests.segment_test_helpers import completed

import dataclasses
import json
import tempfile
import threading
import time
import unittest
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from astrbot_ex.core.actions.authorization import ParentAuthorizationService
from astrbot_ex.core.actions.dispatcher import ActionDispatcher
from astrbot_ex.core.actions.ledger import ActionLedger, OwnerBinding
from astrbot_ex.core.actions.plugin_api import PluginActionAPI
from astrbot_ex.core.actions.service import ActionService
from astrbot_ex.core.decision.catalog import CapabilityCatalog
from astrbot_ex.core.environments.command_contract import (
    CommandContractError,
    CommandContractSeams,
    ControlledGoalRequest,
    Deadline,
    ParentAuthorization,
    SegmentIntentDecision,
    VerificationDecision,
    derive_goal_id,
)
from astrbot_ex.core.environments.manager import EnvironmentManager
from astrbot_ex.core.environments.plugin_api import PluginRosFacade
from astrbot_ex.core.event_bus import EventBus
from astrbot_ex.core.local_plugins import LocalPluginManager
from astrbot_ex.core.plugin_registry import PluginRegistry
from astrbot_ex.core.topic_bus import TopicBus
from tests.test_environments import finish
from tests.test_ros2_command_clients import CommandAdapter, NativeGoal

PLUGIN_ID = "b03_arm"
ACTION_ID = "b03_arm.move.v2"
RESOURCE = "arm_resource"
PORT_ID = "arm"
OTHER_PORT_ID = "arm_b"

ACTION_PORTS = [
    {
        "id": PORT_ID, "direction": "action",
        "message_types": ["fixture_control/action/MoveJoints"],
        "default_topic": "/fixture_arm/move",
        "controlled": {"enabled": True, "actions": [
            {"action_id": ACTION_ID, "resources": [RESOURCE]}]},
    },
    {
        "id": OTHER_PORT_ID, "direction": "action",
        "message_types": ["fixture_control/action/MoveJoints"],
        "default_topic": "/fixture_arm/move_b",
        "controlled": {"enabled": True, "actions": [
            {"action_id": ACTION_ID, "resources": [RESOURCE]}]},
    },
]

PLUGIN_MAIN = """
from astrbot_ex.core.actions.ledger import StopEvidence


class Plugin:
    def __init__(self, context):
        self.context = context
        self.arm = context.ros.action_client('arm')
        self.arm_b = context.ros.action_client('arm_b')
        self.started = []
        self.stopped = []

    def on_action_command(self, command):
        self.started.append(command.command_id)
        return 'accepted'

    def on_action_cancel(self, command_id, reason):
        self.stopped.append(command_id)
        self.context.actions.report(
            command_id, 'canceled',
            stop_evidence=StopEvidence(command_id, True, 'sim-controller',
                                       'parked-' + command_id))
        return 'requested'
"""


class FakeGoalUUID:
    """Minimal ``goal_uuid_message`` stand-in: exposes ``uuid`` as a byte list."""

    def __init__(self, value):
        self.uuid = list(bytes.fromhex(value))


class TestOnlySegmentStore:
    """Test-only ``SegmentIntentStore``; never wired into the product composition root."""

    def __init__(self):
        self.records = []

    def record_intent(self, record):
        self.records.append(record)
        return completed(SegmentIntentDecision("created", record))


class ControllableClock:
    """Deterministic monotonic_ns clock for the send guard."""

    def __init__(self):
        self.ns = time.monotonic_ns()

    def __call__(self):
        return self.ns

    def advance_ns(self, delta):
        self.ns += int(delta)


class ControlledCompositionFixture(unittest.TestCase):
    """Real ledger + dispatcher + service + environment + plugin manager + fake server."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.root = root
        plugin_root = root / "plugins" / "control" / PLUGIN_ID
        plugin_root.mkdir(parents=True)
        (plugin_root / "guide.md").write_text("mock controller stop guide", encoding="utf-8")
        (plugin_root / "plugin.json").write_text(json.dumps({
            "id": PLUGIN_ID, "name": "B03 arm", "version": "1.0.0", "entry": "main.py",
            "provides": ["action_owner"], "enabled_default": True,
            "action_api_version": 2, "observation_guide": "guide.md",
            "actions": [{
                "action_id": ACTION_ID, "description": "Move",
                "schema": {"type": "object", "properties": {}, "additionalProperties": False},
                "resources": [RESOURCE], "operations": ["start", "cancel"],
                "cancel_timeout_ms": 500, "max_duration_ms": 60_000,
            }],
            "ros2": {"ports": ACTION_PORTS},
        }), encoding="utf-8")
        (plugin_root / "config.json").write_text(json.dumps({
            "ros2": {"bindings": {PORT_ID: {"enabled": True},
                                  OTHER_PORT_ID: {"enabled": True}},
                     "revision": 0}}), encoding="utf-8")
        (plugin_root / "main.py").write_text(PLUGIN_MAIN, encoding="utf-8")

        self.event_bus = EventBus()
        self.topic_bus = TopicBus()
        self.registry = PluginRegistry()
        self.ledger = ActionLedger(root / "actions.sqlite3")
        self.dispatcher = ActionDispatcher(self.ledger)
        self.catalog = CapabilityCatalog()
        self.service = ActionService(self.ledger, self.dispatcher, self.catalog,
                                     stop_timeout=2.0)
        self.registry.set_action_lifecycle_guard(self.service.prove_owner_stop)
        self.environment = EnvironmentManager(
            data_root=root, event_bus=self.event_bus, topic_bus=self.topic_bus,
            adapter_factory=lambda mode, config: CommandAdapter())
        finish(self.environment, "ros2")
        self.environment.runtime_running = lambda: True
        self.manager = LocalPluginManager(
            plugins_root=root / "plugins", state_path=root / "state.json",
            registry=self.registry, event_bus=self.event_bus, topic_bus=self.topic_bus,
            environment_manager=self.environment, action_dispatcher=self.dispatcher,
            capability_catalog=self.catalog)
        self.manager.discover()
        self.manager.load_enabled()
        self.record = self.manager.records[PLUGIN_ID]
        self.assertEqual(self.record.status, "enabled", self.record.error)
        self.binding = self.record.action_binding
        self.assertIsNotNone(self.binding)
        self.facade = self.record.ros
        self.plugin = self.record.plugin
        self.actions = self.plugin.context.actions
        self.handle = self.facade.action_client(PORT_ID)
        self.other_handle = self.facade.action_client(OTHER_PORT_ID)
        self.port = self.handle._port
        self.other_port = self.other_handle._port
        self.authorization = self.manager._authorization
        self.assertIsInstance(self.authorization, ParentAuthorizationService)
        self.store = TestOnlySegmentStore()
        self.clock = ControllableClock()
        self.authorization._clock_ns = self.clock
        self.uuid_patch = patch(
            "astrbot_ex.core.environments.ros2.interfaces.goal_uuid_message",
            side_effect=lambda value: FakeGoalUUID(value))
        self.uuid_patch.start()
        self.addCleanup(self.uuid_patch.stop)
        self.addCleanup(self._close)

        self.session = self.authorization.session_id()
        self.assertIsNotNone(self.session)
        self.service.update_versions(config_revision=1, environment_revision=1,
                                     runtime_state="ready")
        self.dispatcher.set_gate(True)
        self.dispatcher.update_context(
            ex_session="biz-session", goal_id="goal-1", goal_revision=1, task_id="task-1",
            allowed_actions=[ACTION_ID], bound_params={ACTION_ID: {}},
            runtime_state="ready", catalog_revision=self.catalog.snapshot().revision,
            config_revision=1, environment_revision=1, ttl_ms=120_000)

    # -- lifecycle ---------------------------------------------------------
    def _close(self):
        self.environment.runtime_running = lambda: False
        try:
            if self.registry.get(PLUGIN_ID) is not None:
                self.registry.set_action_lifecycle_guard(lambda slot, reason: True)
                self.registry.unregister(PLUGIN_ID)
        except Exception:
            pass
        try:
            self.environment.close()
        except Exception:
            pass
        try:
            self.service.close()
        except Exception:
            pass
        # ``ActionDispatcher.close`` raises TimeoutError unless every worker joined;
        # assert explicitly so a bounded-exit failure is visible, not swallowed.
        for thread in (self.dispatcher._worker, self.dispatcher._watchdog,
                       self.dispatcher._notifier):
            self.assertFalse(thread.is_alive(),
                             f"{thread.name} must finish within the bounded close")
        if self.manager._session_unsubscribe is not None:
            self.manager._session_unsubscribe()
            self.manager._session_unsubscribe = None

    # -- helpers -----------------------------------------------------------
    def enable_test_segment_store(self, *, facade=None):
        """Test-only seams: real verifier/guard plus an in-memory segment store."""
        facade = self.facade if facade is None else facade
        facade.command_contract = CommandContractSeams(
            session_id=self.session, verifier=self.authorization,
            segment_store=self.store, send_guard=self.authorization)

    def start_parent(self, command_id="parent-1", *, lease_ms=60_000):
        command = {
            "schema_version": 1, "command_id": command_id, "ex_session": "biz-session",
            "goal_id": "goal-1", "goal_revision": 1, "decision_id": "decision-1",
            "owner": PLUGIN_ID, "plugin_generation": self.binding.generation,
            "action_id": ACTION_ID, "operation": "start", "params": {}, "lease_ms": lease_ms,
        }
        snapshot = self.dispatcher.start(command).result(5)
        self.assertEqual(snapshot.status, "admitted")
        self.wait_for_parent(command_id, "accepted")
        return command_id

    def wait_for_parent(self, command_id, status):
        deadline = time.monotonic() + 5
        snapshot = None
        while time.monotonic() < deadline:
            snapshot = self.ledger.get(command_id).result(2)
            if snapshot is not None and snapshot.status == status:
                return snapshot
            time.sleep(0.005)
        self.fail(f"{command_id} did not reach {status}: {snapshot}")

    def issue(self, parent_command_id="parent-1", port_id=PORT_ID):
        return self.actions.request_parent_authorization(parent_command_id, port_id)

    def request(self, authorization, *, segment_id="seg-1", session_id=None,
                deadline_ns=None, port=True):
        """Build a controlled request on ``port`` (``arm`` by default).

        ``port=False`` targets the second controlled port ``arm_b``.
        """
        target = self.port if port else self.other_port
        goal = target.new_message()  # ``new_message`` already returns a Goal instance
        deadline = Deadline(
            monotonic_ns=(time.monotonic_ns() + 60 * 10 ** 9
                          if deadline_ns is None else deadline_ns),
            session_id=self.session if session_id is None else session_id)
        return ControlledGoalRequest(
            parent_authorization=authorization, segment_id=segment_id,
            goal=goal, deadline=deadline)

    def submit(self, request, *, handle=None):
        handle = self.handle if handle is None else handle
        return handle.send_controlled_goal(request)

    def native_sent(self, port=None):
        port = self.port if port is None else port
        return port.native.sent if port.native is not None else []

    def assert_no_native_goal(self, port=None):
        self.assertEqual(self.native_sent(port), [])

    def assert_issue_rejected(self, code, parent_command_id="parent-1", port_id=PORT_ID,
                              binding=None, facade=None):
        kwargs = {"facade": self.facade if facade is None else facade,
                  "parent_command_id": parent_command_id, "port_id": port_id}
        with self.assertRaises(CommandContractError) as caught:
            self.authorization.issue(binding if binding is not None else self.binding,
                                     **kwargs)
        self.assertEqual(caught.exception.code, code, str(caught.exception))
        return caught.exception

    def assert_send_rejected(self, code, request, *, handle=None):
        handle = self.handle if handle is None else handle
        port = self.port if handle is self.handle else self.other_port
        with self.assertRaises(CommandContractError) as caught:
            handle.send_controlled_goal(request)
        self.assertEqual(caught.exception.code, code, str(caught.exception))
        self.assert_no_native_goal(port)

    def assert_send_rejected_other(self, code, request):
        self.assert_send_rejected(code, request, handle=self.other_handle)


class IssuanceTest(ControlledCompositionFixture):
    """Minimum acceptance 1 and 2: a real admission is required before any issuance."""

    def test_authorization_requires_a_live_admitted_parent_with_held_resources(self):
        self.assert_issue_rejected("authorization_parent_not_live")  # no parent yet
        self.start_parent()
        authorization = self.issue()
        self.assertIsInstance(authorization, ParentAuthorization)
        self.assertEqual(authorization.parent_command_id, "parent-1")
        self.assertEqual(authorization.owner_id, PLUGIN_ID)
        self.assertEqual(authorization.generation, self.binding.generation)
        self.assertEqual(authorization.facade_owner_id, self.facade.owner_id)
        self.assertEqual(authorization.port_id, PORT_ID)
        self.assertEqual(authorization.endpoint_topic, "/fixture_arm/move")
        self.assertEqual(authorization.interface_type, "fixture_control/action/MoveJoints")
        self.assertEqual(authorization.environment_generation, self.port.generation)
        self.assertEqual(authorization.binding_generation, self.port.binding_generation)
        # Resources come from the ledger's real held_resources, never from the request.
        self.assertEqual(authorization.resources, (RESOURCE,))
        self.assertEqual(authorization.session_id, self.environment.snapshot()["session_id"])
        self.assertGreater(authorization.expires_monotonic_ns, self.clock())

    def test_unadmitted_unknown_and_terminal_parents_are_refused(self):
        self.assert_issue_rejected("authorization_parent_not_live", "never-started")
        self.start_parent("parent-1")
        self.assertTrue(self.service.stop_actions("stop before issue"))
        self.wait_for_parent("parent-1", "canceled")
        self.assert_issue_rejected("authorization_parent_not_live", "parent-1")

    def test_wrong_owner_generation_and_port_are_refused(self):
        self.start_parent()
        self.assert_issue_rejected("authorization_scope_mismatch",
                                   binding=OwnerBinding(PLUGIN_ID, self.binding.generation + 1))
        self.assert_issue_rejected("authorization_scope_mismatch",
                                   binding=OwnerBinding("other_owner", self.binding.generation))
        self.assert_issue_rejected("controlled_port_unauthorized", port_id="missing_port")

    def test_uncontrolled_and_forged_policies_never_grant(self):
        self.start_parent()
        # ``ActionDispatcher.register_owner`` parses its own deep copy of the manifest,
        # so the "registered declaration" the issuer compares against is the dispatcher
        # owner's copy, not the plugin record's.
        owner_manifest = self.dispatcher._owners[PLUGIN_ID].manifest
        registered = owner_manifest.ros2_ports[0]
        original = registered["controlled"]
        self.assertEqual(self.port.declaration["controlled"], original)

        def paint(policy):
            # Paint the live port declaration *and* the registered manifest, i.e. the
            # strongest a plug-in-side in-process mutation could ever achieve.
            self.port.declaration["controlled"] = policy
            registered["controlled"] = policy

        try:
            paint({"enabled": False, "actions": {}})
            self.assert_issue_rejected("controlled_port_unauthorized")
            # Declared resources outside the action manifest are not a grant.
            paint({"enabled": True, "actions": {ACTION_ID: (RESOURCE, "smuggled_resource")}})
            self.assert_issue_rejected("controlled_action_undeclared")
            # A policy naming an action the live parent is not running.
            paint({"enabled": True, "actions": {"b03_arm.other.v2": (RESOURCE,)}})
            self.assert_issue_rejected("controlled_action_undeclared")
            # The live port mutated away from the registered manifest is not a grant:
            # here only the port object changes, the registration stays authoritative.
            self.port.declaration["controlled"] = {
                "enabled": True, "actions": {ACTION_ID: (RESOURCE, "extra")}}
            self.assert_issue_rejected("controlled_port_unauthorized")
        finally:
            self.port.declaration["controlled"] = original
            registered["controlled"] = original
        self.assertIsInstance(self.issue(), ParentAuthorization)

    def test_replacing_the_trusted_context_revokes_issuance(self):
        self.start_parent()
        self.dispatcher.update_context(
            ex_session="biz-session", goal_id="goal-1", goal_revision=1,
            task_id="task-1", allowed_actions=[ACTION_ID], bound_params={ACTION_ID: {}},
            runtime_state="ready", catalog_revision=self.catalog.snapshot().revision,
            config_revision=1, environment_revision=1, ttl_ms=120_000)
        self.assert_issue_rejected("authorization_parent_not_live")

    def test_authorization_carries_the_contract_session_not_the_business_session(self):
        """``ex_session`` identifies the business session; the contract session is the env's."""
        self.start_parent()
        authorization = self.issue()
        live = self.dispatcher._live["parent-1"]
        self.assertEqual(live.context.ex_session, "biz-session")
        self.assertEqual(authorization.session_id, self.environment.snapshot()["session_id"])
        self.assertNotEqual(authorization.session_id, "biz-session")
        self.assertEqual(self.manager._contract_seams().session_id,
                         self.environment.snapshot()["session_id"])

    def test_session_change_revokes_an_already_issued_authorization(self):
        self.start_parent()
        self.enable_test_segment_store()
        authorization = self.issue()
        request = self.request(authorization)
        original = self.manager._session_cache
        self.manager._session_cache = "rotated-contract-session"
        try:
            self.assert_send_rejected("authorization_not_verified", request)
        finally:
            self.manager._session_cache = original


class IssuedRecordTest(ControlledCompositionFixture):
    """Minimum acceptance 3 and the unregistered-record rules from the review."""

    def test_plugin_api_accepts_only_two_ids_and_requires_a_parent_authorization(self):
        self.start_parent()
        with self.assertRaises(TypeError):
            self.actions.request_parent_authorization("parent-1", PORT_ID,
                                                      SimpleNamespace(port_id=PORT_ID))
        with self.assertRaises(ValueError):
            self.actions.request_parent_authorization("", PORT_ID)
        with self.assertRaises(ValueError):
            self.actions.request_parent_authorization("parent-1", "")
        api = PluginActionAPI()
        api._bind(self.binding, lambda *args, **kwargs: Future())
        api._bind_authorizer(self.binding, lambda parent, port: ("not", "an", "authorization"))
        with self.assertRaisesRegex(TypeError, "ParentAuthorization"):
            api.request_parent_authorization("parent-1", PORT_ID)
        api._revoke()
        with self.assertRaisesRegex(RuntimeError, "unbound or revoked"):
            api.request_parent_authorization("parent-1", PORT_ID)

    def test_authorizer_binds_once_and_is_cleared_on_revoke(self):
        api = PluginActionAPI()
        api._bind(self.binding, lambda *args, **kwargs: Future())
        real = self.start_parent() and self.issue()
        api._bind_authorizer(self.binding, lambda parent, port: real)
        self.assertIs(api.request_parent_authorization("parent-1", PORT_ID), real)
        with self.assertRaisesRegex(RuntimeError, "cannot be rebound"):
            api._bind_authorizer(self.binding, lambda parent, port: real)
        api._revoke()
        with self.assertRaisesRegex(RuntimeError, "unbound or revoked"):
            api.request_parent_authorization("parent-1", PORT_ID)

    def test_direct_construction_and_a_fresh_mint_are_refused(self):
        self.start_parent()
        self.enable_test_segment_store()
        real = self.issue()
        forged = ParentAuthorization(
            authorization_id="0" * 32, parent_command_id="parent-1", owner_id=PLUGIN_ID,
            generation=self.binding.generation, facade_owner_id=self.facade.owner_id,
            port_id=PORT_ID, endpoint_topic="/fixture_arm/move",
            interface_type="fixture_control/action/MoveJoints",
            environment_generation=self.port.generation,
            binding_generation=self.port.binding_generation, resources=(RESOURCE,),
            expires_monotonic_ns=self.clock() + 10 ** 9, session_id=self.session, task_id="task-1")
        self.assert_send_rejected("invalid_parent_authorization", self.request(forged))
        # A field-complete object minted by the private factory, but never registered.
        from astrbot_ex.core.environments.command_contract import _issue_for_framework
        unregistered = _issue_for_framework(
            parent_command_id=real.parent_command_id, owner_id=real.owner_id,
            generation=real.generation, facade_owner_id=real.facade_owner_id,
            port_id=real.port_id, endpoint_topic=real.endpoint_topic,
            interface_type=real.interface_type,
            environment_generation=real.environment_generation,
            binding_generation=real.binding_generation, resources=real.resources,
            expires_monotonic_ns=real.expires_monotonic_ns, session_id=real.session_id, task_id="task-1")
        self.assert_send_rejected("authorization_not_verified", self.request(unregistered))
        self.assertEqual(self.port.stats["tx_queued"], 0)

    def test_replace_copy_of_a_registered_authorization_is_refused(self):
        self.start_parent()
        self.enable_test_segment_store()
        real = self.issue()
        copied = dataclasses.replace(real)
        self.assertIsNot(copied, real)
        self.assertEqual(copied.authorization_id, real.authorization_id)
        self.assert_send_rejected("authorization_not_verified", self.request(copied))

    def test_mutating_a_registered_authorization_is_detected_by_the_scope_copy(self):
        self.start_parent()
        self.enable_test_segment_store()
        real = self.issue()
        # ``frozen`` is not an argument: prove the independent scope copy catches this.
        # A content-addressed field also breaks the module seal, so the full entry
        # refuses at step 4 first; ``verify`` (which runs after the seal) must report the
        # registry mismatch from the copied scope, not from comparing the object to
        # itself.
        object.__setattr__(real, "endpoint_topic", "/smuggled/topic")
        decision = self.authorization.verify(
            real, port_id=PORT_ID, facade_owner_id=self.facade.owner_id,
            generation=self.port.generation, endpoint_topic="/smuggled/topic",
            interface_type="fixture_control/action/MoveJoints",
            binding_generation=self.port.binding_generation, now_monotonic_ns=self.clock())
        self.assertIs(decision.verified, False)
        self.assertIn("authorization_unregistered", decision.reason)
        self.assert_send_rejected("invalid_parent_authorization", self.request(real))
        # The poisoned record is dropped rather than left usable. The registry is keyed
        # by object identity, so a content address must not be used as the lookup key
        # here: such an assertion would pass vacuously.
        self.assertNotIn(id(real), self.authorization._issued)

    def test_authorization_for_one_port_cannot_be_used_on_another(self):
        self.start_parent()
        self.enable_test_segment_store()
        authorization = self.issue(port_id=PORT_ID)  # issued for ``arm``
        self.assert_send_rejected_other(
            "authorization_not_verified", self.request(authorization))

    def assert_send_rejected_other(self, code, request):
        with self.assertRaises(CommandContractError) as caught:
            self.other_handle.send_controlled_goal(request)
        self.assertEqual(caught.exception.code, code, str(caught.exception))
        self.assert_no_native_goal(self.other_port)

    def test_authorization_from_another_facade_is_refused_at_issue_and_send(self):
        self.start_parent()
        self.enable_test_segment_store()
        outsider = PluginRosFacade(
            plugin_id=PLUGIN_ID, environment_manager=self.environment,
            ports=ACTION_PORTS, bindings={PORT_ID: {"enabled": True}},
            command_contract=CommandContractSeams(
                session_id=self.session, verifier=self.authorization,
                segment_store=self.store, send_guard=self.authorization))
        self.addCleanup(outsider.close)
        self.assert_issue_rejected("authorization_scope_mismatch", facade=outsider)
        real = self.issue()
        outsider_handle = outsider.action_client(PORT_ID)
        with self.assertRaises(CommandContractError) as caught:
            outsider_handle.send_controlled_goal(self.request(real))
        # Step 10 compares the *facade instance* identity before the verifier runs.
        self.assertEqual(caught.exception.code, "authorization_scope_mismatch")
        self.assert_no_native_goal(outsider_handle._port)


class VerifyTest(ControlledCompositionFixture):
    """Review R1 item 1: ``verify`` itself must refuse a revoked/expired parent."""

    def _seams(self):
        return CommandContractSeams(session_id=self.session, verifier=self.authorization)

    def verify(self, authorization):
        return self.authorization.verify(
            authorization, port_id=PORT_ID, facade_owner_id=self.facade.owner_id,
            generation=self.port.generation, endpoint_topic="/fixture_arm/move",
            interface_type="fixture_control/action/MoveJoints",
            binding_generation=self.port.binding_generation,
            now_monotonic_ns=self.clock())

    def test_verify_refuses_parent_immediately_after_cancel_request(self):
        self.start_parent()
        authorization = self.issue()
        self.assertIs(self.verify(authorization).verified, True)
        self.dispatcher.cancel("parent-1", self.binding, "review")
        # No waiting for the ledger callback: the synchronous stop flag is enough.
        decision = self.verify(authorization)
        self.assertIsInstance(decision, VerificationDecision)
        self.assertIs(decision.verified, False)
        self.assertIn("send_permit_revoked", decision.reason)
        self.assertIs(self.dispatcher.parent_send_permit("parent-1", self.binding), False)

    def test_verify_refuses_terminal_parent_after_resource_release(self):
        self.start_parent()
        authorization = self.issue()
        self.assertTrue(self.service.stop_actions("review"))
        released = self.wait_for_parent("parent-1", "canceled")
        self.assertEqual(released.held_resources, ())  # real ledger released the resource
        decision = self.verify(authorization)
        self.assertIs(decision.verified, False)

    def test_verify_refuses_expired_authorization_while_parent_is_live(self):
        self.authorization._ttl_ms = 50
        self.start_parent()
        authorization = self.issue()
        self.assertIs(self.verify(authorization).verified, True)
        self.clock.advance_ns(60 * 1_000_000)  # only 60 ms: the parent lease is intact
        self.assertGreater(self.dispatcher._live["parent-1"].deadline_ns, self.clock())
        decision = self.verify(authorization)
        self.assertIs(decision.verified, False)
        self.assertIn("authorization_expired", decision.reason)

    def test_verify_refuses_the_parent_once_a_required_observation_staled(self):
        """``verify`` shares the dispatcher's required-observation freshness check."""
        self.start_parent()
        authorization = self.issue()
        owner = self.dispatcher._owners[PLUGIN_ID]
        declaration = owner.manifest.by_id(ACTION_ID)
        original_sources = dict(owner.manifest.observation_sources)
        original_required = list(declaration.requires_observations)
        live = self.dispatcher._live["parent-1"]
        context = live.context
        try:
            owner.manifest.observation_sources["pose"] = {
                "topic": "b03_arm.pose", "max_age_ms": 80, "required_fields": []}
            declaration.requires_observations = ["pose"]
            object.__setattr__(context, "observations", (
                SimpleNamespace(source="pose", topic="b03_arm.pose", fields_json="{}",
                                age_ms=0.0, received_ns=time.monotonic_ns()),))
            self.assertIs(self.verify(authorization).verified, True)
            object.__setattr__(context, "observations", (
                SimpleNamespace(source="pose", topic="b03_arm.pose", fields_json="{}",
                                age_ms=0.0,
                                received_ns=time.monotonic_ns() - 100_000_000),))
            decision = self.verify(authorization)
            self.assertIs(decision.verified, False)
            self.assertIn("send_permit_revoked", decision.reason)
            self.assertIs(self.dispatcher.parent_send_permit("parent-1", self.binding), False)
        finally:
            declaration.requires_observations = original_required
            owner.manifest.observation_sources.clear()
            owner.manifest.observation_sources.update(original_sources)
            object.__setattr__(context, "observations", ())

    def test_reissuing_one_parent_segment_keeps_the_queued_authorization_valid(self):
        """Two segments of one parent may share every signed field.

        The registry must therefore key on the issued *object*, not on its content
        address: keying by ``authorization_id`` made the second issuance overwrite
        the first and silently revoke an authorization that was already queued.
        """
        self.start_parent()
        first = self.issue()
        second = self.issue()
        self.assertIsNot(first, second)
        # Same parent, same port, same resources, frozen from the same live facts:
        # the content address is identical, which is exactly why it cannot be the key.
        self.assertEqual(first.authorization_id, second.authorization_id)
        self.assertIs(self.verify(first).verified, True)
        self.assertIs(self.verify(second).verified, True)
        # Both queued segments must still be able to send under their own identity.
        # The port holds one in-flight command at a time (contracts: action
        # capacity=1, overflow=reject_new), so each segment is driven to a terminal
        # state before the next one is queued. Completing the first goal is what
        # proves the second authorization survived the first one's whole lifetime.
        self.enable_test_segment_store()
        ref_a = self.submit(self.request(first, segment_id="seg-a"))
        self.port.flush_one()
        self.assertIs(self.verify(first).verified, True)
        sent = self.native_sent()
        self.assertEqual(len(sent), 1)
        handle = NativeGoal(sent[0].goal_id)
        sent[0].future.set_result(handle)
        self.assertEqual(ref_a.operation.snapshot()["state"], "accepted")
        handle.result_future.set_result(SimpleNamespace(status=4, result=None))
        self.assertEqual(ref_a.operation.snapshot()["state"], "succeeded")

        ref_b = self.submit(self.request(second, segment_id="seg-b"))
        self.port.flush_one()
        self.assertNotEqual(ref_a.goal_id, ref_b.goal_id)
        sent = self.native_sent()
        self.assertEqual(len(sent), 2)
        self.assertEqual({bytes(item.goal_id.uuid).hex() for item in sent},
                         {derive_goal_id("parent-1", "seg-a"),
                          derive_goal_id("parent-1", "seg-b")})
        # A fresh mint is still never accepted on behalf of a registered object.
        from astrbot_ex.core.environments.command_contract import _issue_for_framework
        forged = _issue_for_framework(
            parent_command_id=first.parent_command_id, owner_id=first.owner_id,
            generation=first.generation, facade_owner_id=first.facade_owner_id,
            port_id=first.port_id, endpoint_topic=first.endpoint_topic,
            interface_type=first.interface_type,
            environment_generation=first.environment_generation,
            binding_generation=first.binding_generation, resources=first.resources,
            expires_monotonic_ns=first.expires_monotonic_ns,
            session_id=first.session_id, task_id="task-1")
        self.assertEqual(forged.authorization_id, first.authorization_id)
        self.assertIs(self.verify(forged).verified, False)


class SendGuardTest(ControlledCompositionFixture):
    """Minimum acceptance 4, 5, 6 and 8: the guard, revocation and rebinding."""

    def _send_once(self, segment_id="seg-1"):
        self.start_parent()
        self.enable_test_segment_store()
        authorization = self.issue()
        request = self.request(authorization, segment_id=segment_id)
        reference = self.submit(request)
        self.assertEqual(reference.goal_id, derive_goal_id("parent-1", segment_id))
        self.port.flush_one()
        return authorization, reference

    def test_a_valid_authorization_sends_exactly_one_goal_with_the_derived_uuid(self):
        authorization, reference = self._send_once()
        sent = self.native_sent()
        self.assertEqual(len(sent), 1)
        self.assertEqual(bytes(sent[0].goal_id.uuid).hex(),
                         derive_goal_id("parent-1", "seg-1"))
        self.assertEqual(bytes(sent[0].goal_id.uuid).hex(), reference.goal_id)
        self.assertEqual(reference.operation.snapshot()["binding_generation"],
                         authorization.binding_generation)
        self.assertEqual(self.port.stats["tx_published"], 1)

    def test_real_composition_layer_still_refuses_without_a_segment_store(self):
        self.start_parent()
        authorization = self.issue()
        # No test store: the *product* seams keep segment_store=None.
        self.assertIsNone(self.facade.command_contract.segment_store)
        self.assert_send_rejected("segment_store_unwired", self.request(authorization))
        self.assertEqual(self.port.stats["tx_queued"], 0)

    def test_cancel_after_enqueue_sends_nothing(self):
        self.start_parent()
        self.enable_test_segment_store()
        authorization = self.issue()
        self.submit(self.request(authorization))
        self.assertTrue(self.service.stop_actions("cancel after enqueue"))
        self.port.flush_one()
        self.assert_no_native_goal()

    def _assert_gate_refused_until_review(self):
        # Revoking the gate while an action is live latches the dispatcher into review,
        # so a plain reopen is refused outright. That is the strongest form of "the old
        # authorization never comes back"; the test below the review also proves it.
        with self.assertRaises(RuntimeError):
            self.dispatcher.set_gate(True)
        self.assertTrue(self.dispatcher.blocked)

    def test_gate_revocation_sends_nothing_and_reopening_does_not_revive(self):
        self.start_parent()
        self.enable_test_segment_store()
        authorization = self.issue()
        self.submit(self.request(authorization))
        self.dispatcher.set_gate(False)
        self.port.flush_one()
        self.assert_no_native_goal()
        self._assert_gate_refused_until_review()
        # Even after the parent is provably stopped, the review only unfreezes the
        # gate: the authorization issued under the old epoch stays dead.
        self.assertTrue(self.service.stop_actions("review"))
        self.dispatcher.review_stops().result(5)
        self.dispatcher.set_gate(True)
        self.dispatcher.update_context(
            ex_session="biz-session", goal_id="goal-1", goal_revision=1,
            task_id="task-1", allowed_actions=[ACTION_ID], bound_params={ACTION_ID: {}},
            runtime_state="ready", catalog_revision=self.catalog.snapshot().revision,
            config_revision=1, environment_revision=1, ttl_ms=120_000)
        self.enable_test_segment_store()
        self.assert_send_rejected("authorization_not_verified", self.request(authorization))

    def test_version_revocation_sends_nothing_and_reopening_does_not_revive(self):
        self.start_parent()
        self.enable_test_segment_store()
        authorization = self.issue()
        self.submit(self.request(authorization))
        self.service.update_versions(config_revision=2)
        self.port.flush_one()
        self.assert_no_native_goal()
        self._assert_gate_refused_until_review()
        self.assertTrue(self.service.stop_actions("review"))
        self.dispatcher.review_stops().result(5)
        self.dispatcher.set_gate(True)
        self.dispatcher.update_context(
            ex_session="biz-session", goal_id="goal-1", goal_revision=1,
            task_id="task-1", allowed_actions=[ACTION_ID], bound_params={ACTION_ID: {}},
            runtime_state="ready", catalog_revision=self.catalog.snapshot().revision,
            config_revision=2, environment_revision=1, ttl_ms=120_000)
        self.enable_test_segment_store()
        self.assert_send_rejected("authorization_not_verified", self.request(authorization))

    def test_resource_release_before_the_guard_sends_nothing(self):
        self.start_parent()
        self.enable_test_segment_store()
        authorization = self.issue()
        self.submit(self.request(authorization))
        # Terminal parent: ``_persist`` sets ``send_revoked`` before the ledger report,
        # so the permit is gone before the held resources are released.
        self.assertTrue(self.service.stop_actions("release resources"))
        released = self.wait_for_parent("parent-1", "canceled")
        self.assertEqual(released.held_resources, ())
        self.port.flush_one()
        self.assert_no_native_goal()

    def test_owner_unload_revokes_the_send_permit(self):
        self.start_parent()
        self.enable_test_segment_store()
        authorization = self.issue()
        self.submit(self.request(authorization))
        self.manager.set_enabled(PLUGIN_ID, False)
        self.port.flush_one()
        self.assert_no_native_goal()

    def test_segment_deadline_expiry_sends_nothing_while_the_authorization_is_valid(self):
        self.start_parent()
        self.enable_test_segment_store()
        authorization = self.issue()
        deadline_ns = self.clock() + 2 * 10 ** 9
        self.submit(self.request(authorization, deadline_ns=deadline_ns))
        self.clock.advance_ns(3 * 10 ** 9)  # past the segment, inside the authorization
        self.assertGreater(authorization.expires_monotonic_ns, self.clock())
        self.assertGreater(self.dispatcher._live["parent-1"].deadline_ns, self.clock())
        self.port.flush_one()
        self.assert_no_native_goal()

    def test_deadline_from_another_session_sends_nothing(self):
        self.start_parent()
        self.enable_test_segment_store()
        authorization = self.issue()
        request = self.request(authorization, deadline_ns=self.clock() + 10 ** 9,
                               session_id=self.session)
        self.submit(request)
        # Rewrite the frozen deadlines only on the queued record, as a corrupted store would.
        live_op = next(iter(self.port.operations.values()))
        object.__setattr__(live_op.contract, "deadline_session_id", "other-session")
        self.port.flush_one()
        self.assert_no_native_goal()

    def test_parent_lease_expiry_sends_nothing(self):
        self.start_parent(lease_ms=60_000)
        self.enable_test_segment_store()
        authorization = self.issue()
        self.submit(self.request(authorization))
        self.clock.advance_ns(61 * 10 ** 9)
        self.port.flush_one()
        self.assert_no_native_goal()

    def test_cancel_between_readiness_and_the_guard_is_deterministic(self):
        self.start_parent()
        self.enable_test_segment_store()
        authorization = self.issue()
        self.submit(self.request(authorization))
        binding = self.binding
        dispatcher = self.dispatcher
        parent = "parent-1"

        def ready_then_cancel():
            # ``server_is_ready`` runs *before* the send guard on the same lane. Cancel
            # from another thread and join it here, so the revoke is strictly ordered
            # before ``execute_send`` begins: zero new goals is the only correct answer.
            thread = threading.Thread(
                target=lambda: dispatcher.cancel(parent, binding, "race"), daemon=True)
            thread.start()
            thread.join(5)
            self.assertFalse(thread.is_alive(), "cancel thread must finish in bounded time")
            return True

        self.port.native.server_is_ready = ready_then_cancel
        self.port.flush_one()
        self.assert_no_native_goal()

    def test_execute_send_does_not_wait_for_the_environment_snapshot_lock(self):
        """Review R1 item 3: the guard must not need ``environment._lock``."""
        self.start_parent()
        self.enable_test_segment_store()
        authorization = self.issue()
        self.submit(self.request(authorization))
        environment = self.environment
        releasing = threading.Event()

        def hold_environment_lock():
            with environment._lock:
                releasing.set()
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline and not released.is_set():
                    time.sleep(0.001)

        released = threading.Event()
        holder = threading.Thread(target=hold_environment_lock, daemon=True)
        holder.start()
        self.assertTrue(releasing.wait(5), "the environment lock holder must start")
        try:
            started = time.monotonic()
            self.port.flush_one()
            elapsed = time.monotonic() - started
            self.assertEqual(len(self.native_sent()), 1)
            self.assertLess(elapsed, 2.0,
                            "the send guard must not block on the environment lock")
        finally:
            released.set()
            holder.join(5)
            self.assertFalse(holder.is_alive())

    def test_environment_revocation_under_its_own_lock_races_the_send_bounded(self):
        """The exact pre-existing inversion: ``environment._lock -> dispatcher._lock``.

        ``EnvironmentManager.select`` holds ``environment._lock`` while it calls
        ``action_service.revoke()`` (``dispatcher.set_gate``). A send guard that took the
        environment lock would deadlock against that edge. This test reproduces the
        environment side deterministically and proves both threads finish in bounded time
        with zero new goals.
        """
        self.start_parent()
        self.enable_test_segment_store()
        authorization = self.issue()
        self.submit(self.request(authorization))
        environment = self.environment
        service = self.service
        revoked = threading.Event()

        def revoke_under_environment_lock():
            with environment._lock:
                service.revoke()  # -> dispatcher.set_gate(False) -> dispatcher._lock
                revoked.set()

        revoker = threading.Thread(target=revoke_under_environment_lock, daemon=True)
        revoker.start()
        self.assertTrue(revoked.wait(5), "the revoker must acquire and finish in bounded time")
        revoker.join(5)
        self.assertFalse(revoker.is_alive())
        self.port.flush_one()
        self.assert_no_native_goal()

    def test_rebind_does_not_let_the_old_authorization_be_reused(self):
        self.start_parent()
        self.enable_test_segment_store()
        authorization = self.issue()
        generation = self.port.generation
        old_binding_generation = self.port.binding_generation
        self.port.unavailable("rebind")
        self.environment.attach_port(self.port)
        self.assertEqual(self.port.generation, generation)  # same environment generation
        self.assertGreater(self.port.binding_generation, old_binding_generation)
        self.assert_send_rejected("authorization_not_verified", self.request(authorization))

    def test_parent_stop_blocks_new_motion_but_the_sent_goal_cancel_keeps_its_id(self):
        authorization, reference = self._send_once()
        sent = self.native_sent()
        self.assertEqual(len(sent), 1)
        goal_id = reference.goal_id
        # The fake server accepts the goal so the cancel path has a handle to chase.
        handle = NativeGoal(sent[0].goal_id)
        sent[0].future.set_result(handle)
        self.assertEqual(reference.operation.snapshot()["state"], "accepted")

        # Parent stop: no new motion may be authorized.
        self.assertTrue(self.service.stop_actions("parent stop"))
        self.wait_for_parent("parent-1", "canceled")
        self.assert_issue_rejected("authorization_parent_not_live")

        # Cancelling the already-sent goal still goes through, on the original uuid.
        self.assertTrue(reference.operation.cancel().accepted)
        self.port.flush_one()
        self.assertEqual(handle.cancel_calls, 1)
        self.assertEqual(reference.goal_id, goal_id)
        self.assertEqual(reference.goal_id, derive_goal_id("parent-1", "seg-1"))
        self.assertEqual(len(self.native_sent()), 1)  # never re-sent


class CompositionSeamTest(unittest.TestCase):
    """Minimum acceptance 9 at the seam level, plus the lock-free session read."""

    def test_seams_refuse_before_the_environment_session_exists_and_wire_after(self):
        class StubEnvironment:
            def __init__(self):
                self.session = None
                self.snapshot_calls = 0

            def snapshot(self):
                self.snapshot_calls += 1
                return {"session_id": self.session}

        class StubDispatcher:
            def __init__(self):
                self._lock = threading.RLock()
                self._owners = {}

        stub_environment = StubEnvironment()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            event_bus = EventBus()
            manager = LocalPluginManager(
                plugins_root=root / "plugins", state_path=root / "state.json",
                registry=PluginRegistry(), event_bus=event_bus, topic_bus=TopicBus(),
                environment_manager=stub_environment, action_dispatcher=StubDispatcher())
            empty = manager._contract_seams()
            self.assertIsNone(empty.session_id)
            self.assertIsNone(empty.verifier)
            self.assertIsNone(empty.send_guard)
            self.assertIsNone(empty.segment_store)

            stub_environment.session = "environment-session-1"
            event_bus.emit("environment_changed", "environment switched")
            wired = manager._contract_seams()
            self.assertEqual(wired.session_id, "environment-session-1")
            self.assertIs(wired.verifier, manager._authorization)
            self.assertIs(wired.send_guard, manager._authorization)
            # The product composition layer never wires a real segment store.
            self.assertIsNone(wired.segment_store)
            # Reading the contract session never calls back into the environment.
            before = stub_environment.snapshot_calls
            self.assertEqual(manager._contract_session(), "environment-session-1")
            self.assertEqual(stub_environment.snapshot_calls, before)

    def test_a_manager_without_an_action_dispatcher_keeps_the_legacy_behaviour(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manager = LocalPluginManager(
                plugins_root=root / "plugins", state_path=root / "state.json",
                registry=PluginRegistry(), event_bus=EventBus(), topic_bus=TopicBus())
            self.assertIsNone(manager._authorization)
            self.assertIsNone(manager._contract_seams().verifier)
            self.assertIsNone(manager._contract_seams().send_guard)
            self.assertIsNone(manager._contract_session())


class ParentSendPermitObservationTest(ControlledCompositionFixture):
    """Review R1 item 2: ``parent_send_permit`` keeps the observation freshness check."""

    def test_parent_send_permit_keeps_required_observation_freshness(self):
        self.start_parent()
        live = self.dispatcher._live["parent-1"]
        context = live.context
        # The manifest of this fixture requires no observation; install one declared
        # requirement on the *registered* owner manifest and a matching stale packet so
        # the two guards can be compared on the same live state.
        declaration = self.dispatcher._owners[PLUGIN_ID].manifest.by_id(ACTION_ID)
        owner_manifest = self.dispatcher._owners[PLUGIN_ID].manifest
        original_sources = dict(owner_manifest.observation_sources)
        original_required = list(declaration.requires_observations)
        try:
            owner_manifest.observation_sources["pose"] = {
                "topic": "b03_arm.pose", "max_age_ms": 80, "required_fields": []}
            declaration.requires_observations = ["pose"]
            fresh = SimpleNamespace(source="pose", topic="b03_arm.pose", fields_json="{}",
                                    age_ms=0.0, received_ns=time.monotonic_ns())
            stale = SimpleNamespace(source="pose", topic="b03_arm.pose", fields_json="{}",
                                    age_ms=0.0, received_ns=time.monotonic_ns() - 100_000_000)
            for observation, expected in ((fresh, True), (stale, False)):
                object.__setattr__(context, "observations", (observation,))
                self.assertIs(self.dispatcher._execution_guard(
                    live.command, self.dispatcher._owners[PLUGIN_ID]), expected)
                self.assertIs(
                    self.dispatcher.parent_send_permit("parent-1", self.binding), expected,
                    "parent_send_permit must keep the required observation freshness")
        finally:
            declaration.requires_observations = original_required
            owner_manifest.observation_sources.clear()
            owner_manifest.observation_sources.update(original_sources)
            object.__setattr__(context, "observations", ())


class PortRecreationTest(ControlledCompositionFixture):
    """Closing a port and recreating the same id must not revive the old authority.

    ``action_client(PORT_ID).close()`` removes the handle, so the next
    ``action_client(PORT_ID)`` builds a brand-new ``_Port`` object. Before the fix that
    object restarted ``binding_generation`` at 0 and the following attach made it 1 --
    exactly the pair the closed port had reported, so every numeric scope field of an
    already-issued authorization matched again. The scope must identify the *binding
    incarnation*, not a small number that a fresh object can replay.
    """

    def verify_current_port(self, authorization):
        """Verify against whichever port object the fixture currently holds."""
        return self.authorization.verify(
            authorization, port_id=PORT_ID, facade_owner_id=self.facade.owner_id,
            generation=self.port.generation,
            endpoint_topic=self.port.resolved_topic or self.port.binding["topic"],
            interface_type=self.port.binding["message_type"],
            binding_generation=self.port.binding_generation,
            now_monotonic_ns=self.clock())

    def test_recreating_a_closed_port_revokes_the_old_authorization(self):
        self.start_parent()
        self.enable_test_segment_store()
        authorization = self.issue()
        old_port = self.port
        old_scope = (old_port.generation, old_port.binding_generation)
        self.handle.close()
        self.handle = self.facade.action_client(PORT_ID)
        self.port = self.handle._port
        self.assertIsNot(self.port, old_port)
        self.assertTrue(old_port.closed)
        # The trap: same environment generation, and a binding generation that a
        # recreated object could reproduce if it restarted its own counter.
        self.assertEqual(self.port.generation, old_scope[0])
        self.assertNotEqual((self.port.generation, self.port.binding_generation), old_scope,
                            "a recreated port must not report the closed port's scope")
        self.assertIs(self.verify_current_port(authorization).verified, False)

    def test_recreating_a_closed_port_sends_zero_goals_for_the_old_authorization(self):
        self.start_parent()
        self.enable_test_segment_store()
        authorization = self.issue()
        old_port = self.port
        old_scope = (old_port.generation, old_port.binding_generation)
        self.handle.close()
        self.handle = self.facade.action_client(PORT_ID)
        self.port = self.handle._port
        try:
            self.submit(self.request(authorization, segment_id="old-port-segment"))
        except CommandContractError:
            pass  # rejecting at enqueue is an equally valid refusal
        self.port.flush_one()
        self.assertEqual(self.native_sent(), [],
                         f"old authority reached a new endpoint: old={old_scope}, "
                         f"new={(self.port.generation, self.port.binding_generation)}")
        # Positive control: the replacement port is fully usable with fresh authority.
        fresh = self.issue()
        self.submit(self.request(fresh, segment_id="fresh-port-segment"))
        self.port.flush_one()
        self.assertEqual(len(self.native_sent()), 1)

    def test_a_rebound_same_instance_still_invalidates_the_old_authorization(self):
        # The ordinary rebind path keeps its original meaning: same object, new binding.
        self.start_parent()
        self.enable_test_segment_store()
        authorization = self.issue()
        before = self.port.binding_generation
        self.port.unavailable("rebind")
        self.environment.attach_port(self.port)
        self.assertGreater(self.port.binding_generation, before)
        self.assertIs(self.verify_current_port(authorization).verified, False)


class PersistRevocationPointTest(ControlledCompositionFixture):
    """Review item: the synchronous revocation point lives in ``_persist`` itself."""

    def test_terminal_persist_sets_send_revoked_before_the_ledger_report(self):
        self.start_parent()
        live = self.dispatcher._live["parent-1"]
        self.assertFalse(live.send_revoked)
        ledger = self.ledger
        observed = {}
        original_report = ledger.report

        def reporting(*args, **kwargs):
            # ``send_revoked`` must already be visible before the durable report starts.
            observed["send_revoked"] = live.send_revoked
            observed["live_status"] = live.status
            return original_report(*args, **kwargs)

        ledger.report = reporting
        try:
            self.assertTrue(self.service.stop_actions("revocation point"))
        finally:
            ledger.report = original_report
        self.assertEqual(observed.get("send_revoked"), True)
        self.assertNotIn(observed.get("live_status"), ("canceled",))


if __name__ == "__main__":
    unittest.main()

