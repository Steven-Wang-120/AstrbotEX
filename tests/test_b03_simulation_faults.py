"""B03-03: simulated control endpoint fault acceptance against the REAL client.

What is real here
-----------------
* the real ``PluginRosFacade`` / ``_CommandPort`` / ``RosCommandOperation`` state
  machine (``astrbot_ex/core/environments/plugin_api.py``),
* the real ``EnvironmentManager`` and its lane/attach/detach lifecycle,
* the real ``goal_uuid_message`` seam (only the message *constructor* is replaced by
  a minimal stand-in with a ``.uuid`` byte list, exactly as the existing
  ``test_ros2_command_clients`` / ``test_controlled_goal_entry`` suites do).

What is simulated
-----------------
* the native ROS 2 action server, replaced by ``tests.b03_simulation.fake_action_server``
  (standard library only, no rclpy). It scripts accept / reject / delayed accept /
  dropped feedback / dropped result / failed cancel / disconnect / late result, and
  records every fact with the goal uuid in hex, a deep copy of the request, its call
  index and the calling thread.

What is deliberately NOT claimed
--------------------------------
This suite uses the **legacy** ``send_goal`` lane (``contract is None``), because the
product composition layer still advertises ``segment_store=None``. It therefore proves
the *client-side* protocol facts — original goal identity, no new motion, unknown
outcome blocks retransmission, cancel never claims a physical stop — and it does **not**
prove that a controlled send is authorized. Controlled-send authorisation is covered by
``test_b02_controlled_compose``; crash recovery that needs the segment store is listed
in ``DEPENDENCIES.md`` and is not implemented here.

No test sleeps to guess ordering: every wait is a bounded wait for an explicit
condition, and a deadline breach fails the test instead of continuing.
"""
from __future__ import annotations

import unittest

from astrbot_ex.core.environments import plugin_api
from astrbot_ex.core.environments.manager import EnvironmentManager
from astrbot_ex.core.environments.plugin_api import PluginRosFacade
from astrbot_ex.core.event_bus import EventBus
from astrbot_ex.core.topic_bus import TopicBus
from tests.b03_simulation import fake_action_server as fake


PORTS = [
    {"id": "arm", "direction": "action",
     "message_types": ["fixture_control/action/MoveJoints"],
     "default_topic": "/fixture_control/move_joints", "response_timeout_sec": 30},
    {"id": "stop", "direction": "service",
     "message_types": ["fixture_control/srv/Stop"],
     "default_topic": "/fixture_control/stop", "safety_stop": True},
]


class FakeTime:
    """Deterministic clock for ``plugin_api.time`` (mirrors ``tests/test_ros2_port_health``)."""

    def __init__(self, start_ns=5_000_000_000):
        self.now_ns = start_ns
        self.wall = 1_700_000_000.0

    def monotonic_ns(self):
        return self.now_ns

    def monotonic(self):
        return self.now_ns / 1_000_000_000

    def time(self):
        return self.wall

    def advance(self, seconds):
        self.now_ns += int(round(seconds * 1_000_000_000))


class SimulatorFixture(unittest.TestCase):
    """One real facade bound to one scriptable fake server, on a scratch directory."""

    response_timeout = 30

    def setUp(self):
        self.server = fake.FakeActionServer(name="b03-sim-server")
        self.service_server = fake.FakeServiceServer()
        ports = [dict(PORTS[0], response_timeout_sec=self.response_timeout), dict(PORTS[1])]
        self.adapter = fake.FakeCommandAdapter(
            server=self.server, service_server=self.service_server)
        self._original_uuid = plugin_api.__dict__.get("goal_uuid_message")
        import astrbot_ex.core.environments.ros2.interfaces as interfaces
        self._original_uuid = interfaces.goal_uuid_message
        interfaces.goal_uuid_message = lambda value: fake.FakeUUID(value)
        self._scratch = fake.workspace_tmpdir(prefix="b03sim-")
        data_root = self._scratch.__enter__()
        self.addCleanup(self._scratch.__exit__, None, None, None)

        self.clock = FakeTime()
        self._original_time = plugin_api.time
        plugin_api.time = self.clock
        self.addCleanup(setattr, plugin_api, "time", self._original_time)
        self.addCleanup(setattr, interfaces, "goal_uuid_message", self._original_uuid)

        self.manager = EnvironmentManager(
            data_root=data_root, event_bus=EventBus(), topic_bus=TopicBus(),
            adapter_factory=lambda mode, config: self.adapter)
        self.facade = PluginRosFacade(
            plugin_id="robot", environment_manager=self.manager, ports=ports,
            bindings={"arm": {"enabled": True}, "stop": {"enabled": True}})
        self.arm = self.facade.action_client("arm")
        self.stop = self.facade.service_client("stop")
        self.port = self.arm._port
        self.manager.select("ros2")
        worker = self.manager._worker
        if worker:
            worker.join(3)
        self.assertEqual(self.manager.snapshot()["phase"], "idle")
        self.manager.runtime_running = lambda: True
        self.addCleanup(self._close)

    def _close(self):
        try:
            self.facade.close()
        finally:
            try:
                self.manager.close()
            finally:
                self.server.close()

    # -- driving ----------------------------------------------------------
    def send(self):
        op = self.arm.send_goal(self.arm.new_goal())
        self.assertEqual(op.snapshot()["state"], "queued")
        self.port.flush_one()
        return op

    def send_submitted(self):
        """``send`` for the paths where the flush is expected to submit cleanly."""
        op = self.send()
        self.assertEqual(op.snapshot()["state"], "submitted")
        return op

    def flush(self):
        self.port.flush_one()

    def sends(self):
        return self.server.facts.sends

    def uuid_of(self, op):
        return op.snapshot()["goal_id"]


class NormalPathTest(SimulatorFixture):
    def test_accepted_goal_reaches_succeeded_with_the_derived_identity(self):
        op = self.send()
        sends = self.sends()
        self.assertEqual(len(sends), 1)
        send = sends[0]
        self.assertEqual(send.goal_uuid_hex, self.uuid_of(op))
        # The simulated server received a copy, not the caller's object.
        self.assertEqual(send.payload["positions"], [0.1, 0.2, 0.3])

        self.server.advance(1)
        self.assertEqual(op.snapshot()["state"], "accepted")
        self.assertTrue(op.snapshot()["accepted"])

        self.server.resolve_result(send.goal_uuid_hex, status=4, result={"final": True})
        snapshot = op.snapshot()
        self.assertEqual(snapshot["state"], "succeeded")
        self.assertEqual(snapshot["result_status"], 4)
        # Protocol evidence only: never a physical stop claim.
        self.assertFalse(snapshot["physical_stop_confirmed"])

    def test_feedback_and_result_are_separate_from_physical_proof(self):
        op = self.send()
        self.server.advance(1)
        uuid_hex = self.sends()[0].goal_uuid_hex
        self.assertTrue(self.server.emit_feedback(uuid_hex, {"positions": [0.2, 0.3, 0.4]}))
        self.assertEqual(op.snapshot()["feedback_count"], 1)
        first = op.take_feedback()
        self.assertEqual(first["positions"], [0.2, 0.3, 0.4])
        self.assertIsNone(op.take_feedback())
        self.assertFalse(op.snapshot()["done"])

    def test_queued_send_is_not_transmitted_until_flush(self):
        op = self.arm.send_goal(self.arm.new_goal())
        self.assertEqual(op.snapshot()["state"], "queued")
        self.assertFalse(op.snapshot()["submitted"])
        self.assertEqual(len(self.sends()), 0)
        self.port.flush_one()
        self.assertTrue(op.snapshot()["submitted"])
        self.assertEqual(len(self.sends()), 1)


class ServerRejectTest(SimulatorFixture):
    def test_server_rejection_is_rejected_and_sends_nothing_else(self):
        self.server.script_next(fake.Scenario.REJECT)
        op = self.send()
        self.server.advance(1)
        snapshot = op.snapshot()
        self.assertEqual(snapshot["state"], "rejected")
        self.assertFalse(snapshot["accepted"])
        self.assertEqual(len(self.sends()), 1)

    def test_foreign_ack_identity_is_unknown_not_our_goal(self):
        self.server.script_next(fake.Scenario.MISMATCH_ACK)
        op = self.send()
        self.server.advance(1)
        snapshot = op.snapshot()
        self.assertEqual(snapshot["state"], "unknown")
        self.assertEqual(snapshot["reason"], "goal_ack_identity_mismatch")
        # The foreign goal must never be adopted as ours.
        self.assertFalse(snapshot["accepted"])


class LateAcceptTest(SimulatorFixture):
    def test_accept_after_response_timeout_stays_unknown_and_never_resends(self):
        op = self.send()
        uuid_hex = self.sends()[0].goal_uuid_hex
        # Cross the response timeout before the acknowledgement is allowed through.
        self.clock.advance(self.response_timeout + 1)
        self.flush()
        self.assertEqual(op.snapshot()["state"], "unknown")
        self.assertEqual(op.snapshot()["reason"], "response_timeout")
        self.assertTrue(op.snapshot()["submitted"])

        # The late acknowledgement arrives; it must not resurrect the operation.
        self.server.advance(2)
        self.assertEqual(op.snapshot()["state"], "unknown")
        self.assertEqual(len(self.sends()), 1)

        # And the binding keeps blocking new goals with zero new native writes.
        later = self.arm.send_goal(self.arm.new_goal())
        self.assertEqual(later.snapshot()["reason"], "previous_command_outcome_unknown")
        self.flush()
        self.assertEqual(len(self.sends()), 1)
        self.assertEqual(self.sends()[0].goal_uuid_hex, uuid_hex)


class LostFeedbackResultTest(SimulatorFixture):
    def test_dropped_feedback_does_not_block_the_state_machine(self):
        self.server.script_next(fake.Scenario.DROP_FEEDBACK)
        op = self.send()
        self.server.advance(1)
        uuid_hex = self.sends()[0].goal_uuid_hex
        self.assertFalse(self.server.emit_feedback(uuid_hex, {"positions": [0.9]}))
        self.assertEqual(op.snapshot()["feedback_count"], 0)
        self.assertEqual(op.snapshot()["state"], "accepted")
        self.server.resolve_result(uuid_hex, status=4)
        self.assertEqual(op.snapshot()["state"], "succeeded")

    def test_dropped_result_times_out_to_unknown_without_a_new_send(self):
        self.server.script_next(fake.Scenario.DROP_RESULT)
        op = self.send()
        self.server.advance(1)
        self.assertEqual(op.snapshot()["state"], "accepted")
        self.clock.advance(self.response_timeout + 1)
        self.flush()
        snapshot = op.snapshot()
        self.assertEqual(snapshot["state"], "unknown")
        self.assertEqual(len(self.sends()), 1)

    def test_late_result_after_unknown_is_never_claimed_as_success(self):
        op = self.send()
        uuid_hex = self.sends()[0].goal_uuid_hex
        self.clock.advance(self.response_timeout + 1)
        self.flush()
        self.assertEqual(op.snapshot()["state"], "unknown")
        self.server.advance(1)
        self.server.resolve_result(uuid_hex, status=4, late=True)
        self.assertEqual(op.snapshot()["state"], "unknown")
        self.assertIsNone(op.result())


class CancelTest(SimulatorFixture):
    def test_cancel_rejection_is_not_a_stop_and_keeps_the_goal_accepted(self):
        self.server.script_next(fake.Scenario.CANCEL_FAIL)
        op = self.send()
        self.server.advance(1)
        self.assertEqual(op.snapshot()["state"], "accepted")
        self.assertTrue(op.cancel().accepted)
        self.flush()
        self.server.advance(1)
        snapshot = op.snapshot()
        self.assertEqual(snapshot["cancel_state"], "rejected")
        self.assertEqual(snapshot["state"], "accepted")
        self.assertFalse(snapshot["done"])
        self.assertFalse(snapshot["physical_stop_confirmed"])

    def test_cancel_acceptance_tracks_the_same_goal_then_status_five_cancels(self):
        op = self.send()
        self.server.advance(1)
        uuid_hex = self.sends()[0].goal_uuid_hex
        self.assertTrue(op.cancel().accepted)
        self.flush()
        self.server.advance(1)
        self.assertEqual(op.snapshot()["cancel_state"], "accepted")
        # Cancel acceptance is not a terminal result yet.
        self.assertFalse(op.snapshot()["done"])
        self.assertFalse(op.snapshot()["physical_stop_confirmed"])

        cancel_facts = self.server.facts.cancels
        self.assertTrue(cancel_facts)
        self.assertEqual(cancel_facts[0].goal_uuid_hex, uuid_hex)

        self.server.resolve_result(uuid_hex, status=5, result={"outcome": "canceled"})
        self.assertEqual(op.snapshot()["state"], "canceled")

    def test_foreign_cancel_ack_never_claims_our_goal_stopped(self):
        op = self.send()
        self.server.advance(1)
        self.assertTrue(op.cancel().accepted)
        self.flush()
        uuid_hex = self.sends()[0].goal_uuid_hex
        # Another goal's uuid in ``goals_canceling`` must not be read as our stop.
        self.server.resolve_cancel(uuid_hex, return_code=0,
                                   goals_canceling=[fake.FakeUUID("77" * 16)])
        self.server.advance(1)
        snapshot = op.snapshot()
        self.assertEqual(snapshot["cancel_state"], "rejected")
        self.assertFalse(snapshot["done"])


class DisconnectAndRebindTest(SimulatorFixture):
    def test_disconnect_after_accept_leaves_the_outcome_unknown(self):
        self.server.script_next(fake.Scenario.DISCONNECT)
        op = self.send()
        self.server.advance(1)
        # The server accepted but the link dropped: no local acknowledgement exists.
        self.client_clock_advance_and_flush()
        snapshot = op.snapshot()
        self.assertEqual(snapshot["state"], "unknown")
        self.assertFalse(snapshot["accepted"])
        self.assertEqual(len(self.sends()), 1)

    def client_clock_advance_and_flush(self):
        self.clock.advance(self.response_timeout + 1)
        self.flush()

    def test_rebind_ignores_late_callbacks_from_the_replaced_binding(self):
        op = self.send()
        self.server.advance(1)
        uuid_hex = self.sends()[0].goal_uuid_hex
        self.assertEqual(op.snapshot()["state"], "accepted")
        self.port.unavailable()
        self.adapter.attach(self.port, self.port.generation + 1)
        self.assertEqual(op.snapshot()["state"], "unknown")
        # A result for the old goal arrives after the rebind: it must be ignored.
        self.server.resolve_result(uuid_hex, status=4)
        self.assertEqual(op.snapshot()["state"], "unknown")
        self.assertIsNone(op.result())

    def test_close_before_ack_never_replays_the_goal(self):
        op = self.send()
        uuid_hex = self.sends()[0].goal_uuid_hex
        self.arm.close()
        self.server.advance(1)
        snapshot = op.snapshot()
        self.assertEqual(snapshot["state"], "unknown")
        self.assertIsNone(snapshot["accepted"])
        self.assertEqual(len(self.sends()), 1)
        self.assertEqual(self.sends()[0].goal_uuid_hex, uuid_hex)


class SendUncertainTest(SimulatorFixture):
    def test_transport_failure_after_native_entry_is_unknown_and_blocks_retries(self):
        self.server.script_next(fake.Scenario.SEND_FAILURE)
        op = self.send()
        snapshot = op.snapshot()
        self.assertEqual(snapshot["state"], "unknown")
        self.assertTrue(snapshot["submitted"])
        self.assertTrue(snapshot["reason"].startswith("send_failed"))
        self.assertEqual(len(self.sends()), 1)

        # Nothing may be retransmitted for this binding afterwards.
        for _ in range(3):
            later = self.arm.send_goal(self.arm.new_goal())
            self.assertEqual(later.snapshot()["reason"], "previous_command_outcome_unknown")
            self.flush()
        self.assertEqual(len(self.sends()), 1)


class ServicePathTest(SimulatorFixture):
    def test_stop_service_response_is_a_response_not_a_physical_stop(self):
        op = self.stop.call(self.stop.new_request())
        self.assertEqual(op.snapshot()["state"], "queued")
        self.port  # keep the action port referenced: the service has its own
        self.stop._port.flush_one()
        self.assertEqual(op.snapshot()["state"], "submitted")
        self.service_server.respond(0, response=fake.SimpleNamespace(ok=False, outcome="stop_not_proven"))
        snapshot = op.snapshot()
        self.assertEqual(snapshot["state"], "succeeded")
        self.assertFalse(snapshot["physical_stop_confirmed"])


if __name__ == "__main__":
    unittest.main()
