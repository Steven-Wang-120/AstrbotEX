from __future__ import annotations

import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from astrbot_ex.core.actions.ledger import OwnerBinding
from astrbot_ex.core.actions.models import parse_action_manifest
from astrbot_ex.core.decision.action_prompts import ActionPrompts
from astrbot_ex.core.decision.backends.openai_json import OpenAIJsonBackend
from astrbot_ex.core.decision.catalog import CapabilityInput
from astrbot_ex.core.step_input import parse_injection_batch
from tests import test_decision_service as fixtures
from tests import test_upper_control_e2e as control
from tests.test_decision_management_http import ManagementHTTPFixture
from tests.test_goal_manager import make_catalog
from tests.test_upper_control_e2e import upper_batch


def move(owner, meters):
    return {"action_id": f"{owner}.move.v1", "params": {"meters": meters}}


def install_demo_catalog(catalog, *, prompt):
    entry = make_catalog().snapshot().entries[0]
    entry["manifest"]["actions"][0]["prompt"] = prompt
    manifest = parse_action_manifest(entry["manifest"], owner="arm")
    catalog.refresh([CapabilityInput("arm", 1, manifest, {}, entry["guide"], True, "1")])


def install_legacy_plugin(server, root):
    plugin = root / "plugins" / "special" / "legacy_lamp"
    plugin.mkdir(parents=True)
    (plugin / "main.py").write_text("class Plugin:\n    pass\n", encoding="utf-8")
    (plugin / "plugin.json").write_text(json.dumps({
        "id": "legacy_lamp", "name": "Legacy Lamp", "version": "1", "entry": "main.py",
        "provides": ["tool_plugin"], "enabled_default": True,
        "actions": [{"action_id": "legacy_lamp.set.v1", "topic": "legacy_lamp.command",
                     "description": "Set test lamp state", "prompt": "Use the requested on state",
                     "schema": {"type": "object", "properties": {"on": {"type": "boolean"}},
                                "required": ["on"], "additionalProperties": False},
                     "requires_runtime_state": ["running"]}],
    }), encoding="utf-8")
    server.local_plugins.discover()
    server.local_plugins.load_enabled()


class ModelServer:
    """A loopback Chat Completions endpoint with controllable output."""
    def __init__(self, actions):
        self.actions, self.requests = actions, []
        model = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                body = json.loads(request["messages"][1]["content"])
                model.requests.append((self.path, self.headers.get("Authorization"), body))
                actions = model.actions if body["actions"] else []
                response = json.dumps({"choices": [{"finish_reason": "stop", "message": {
                    "role": "assistant", "content": json.dumps({"actions": actions}),
                }}]}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(response)))
                self.end_headers()
                self.wfile.write(response)

            def log_message(self, *_):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1"
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": .02})
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.thread.join(2)
        self.server.server_close()


class ActionPromptHTTPTests(ManagementHTTPFixture, unittest.TestCase):
    def catalog(self):
        code, data, _ = self.request("/api/v1/ex/decision/action-prompts")
        self.assertEqual(code, 200)
        return data

    def install(self, prompt="Default notes"):
        install_demo_catalog(self.server.decision_service.catalog, prompt=prompt)

    def save_prompt(self, catalog, prompt):
        row = catalog["actions"][0]
        return self.write("/action-prompts", {"action_key": row["action_key"], "prompt": prompt,
            "prompt_revision": catalog["prompt_revision"], "action_version": row["action_version"]},
            version=catalog)

    def test_overrides_persist_and_stale_plugin_defaults_win(self):
        self.assertEqual(self.request("/api/v1/ex/decision/action-prompts", authorization=False)[0], 401)
        self.install()
        original = self.catalog()
        code, saved, _ = self.save_prompt(original, "Use meters, not centimeters.")
        self.assertEqual(code, 200)
        self.assertEqual(saved["actions"][0]["prompt_source"], "override")
        self.assertEqual(self.save_prompt(original, "Concurrent edit")[1]["code"], "action_prompt_revision_conflict")
        self.server.decision_management.action_prompts.reload()
        self.assertEqual(self.catalog()["actions"][0]["prompt"], "Use meters, not centimeters.")
        self.install("Updated plugin notes")
        current = self.catalog()
        self.assertEqual(current["actions"][0]["prompt"], "Updated plugin notes")
        self.assertEqual(current["actions"][0]["prompt_source"], "stale")
        self.assertEqual(self.save_prompt(saved, "Old version")[1]["code"], "action_manifest_changed")
        self.assertEqual(self.save_prompt(current, None)[1]["actions"][0]["prompt_source"], "default")
        self.assert_idle()

    def test_preview_uses_saved_model_and_unsaved_notes_without_dispatch(self):
        model = ModelServer([move("arm", 3), move("arm", 4)])
        self.addCleanup(model.close)
        self.install()
        config = self.get_config()["saved"]
        config["backend"] = "openai_json"
        config["openai_json"]["service_connection"].update(base_url=model.url, model="local-test", auth_mode="bearer")
        self.assertEqual(self.write("/config", {"config": config})[0], 200)
        self.assertEqual(self.write("/secret", {"provider": "openai_json", "action": "set", "value": "local-model-token"})[0], 200)
        code, accepted, _ = self.write("/test", {"provider": "openai_json"})
        self.assertEqual(code, 202)
        probe = self.operation(accepted)["result"]
        self.assertTrue(probe["ok"], probe)
        row = self.catalog()["actions"][0]
        text = "移动三米，再移动四米"
        draft = {"action_key": row["action_key"], "action_version": row["action_version"], "prompt": "Use this unsaved draft"}
        code, accepted, _ = self.write("/action-preview", {"instruction": text, "draft": draft})
        self.assertEqual(code, 202)
        operation = self.operation(accepted)
        self.assertEqual(operation["state"], "succeeded", operation)
        self.assertEqual([item["params"]["meters"] for item in operation["result"]["actions"]], [3, 4])
        path, bearer, received = model.requests[-1]
        self.assertEqual(path, "/v1/chat/completions")
        self.assertEqual(bearer, "Bearer local-model-token")
        self.assertEqual(received["instruction"], text)
        self.assertEqual(received["actions"][0]["prompt"], draft["prompt"])
        self.assertEqual(self.catalog()["actions"][0]["prompt"], "Default notes")
        self.assert_idle()

    def test_legacy_prompt_preview_and_terminal_publish(self):
        legacy = {"action_id": "legacy_lamp.set.v1", "params": {"on": True}}
        model = ModelServer([legacy])
        self.addCleanup(model.close)
        install_legacy_plugin(self.server, self.root)
        self.assertEqual(self.server.decision_management.action_prompts.registered_actions(),
                         [{"action_id": "legacy_lamp.set.v1", "available": True}])
        original = self.catalog()
        row = original["actions"][0]
        self.assertTrue(row["available"], row)
        self.assertTrue(row["dispatch_only"])
        self.assertEqual(row["prompt"], "Use the requested on state")
        self.assertEqual(self.save_prompt(original, "Use true to turn the lamp on")[0], 200)
        config = self.get_config()["saved"]
        config["backend"] = "openai_json"
        config["openai_json"]["service_connection"].update(base_url=model.url, model="local-test")
        self.assertEqual(self.write("/config", {"config": config})[0], 200)
        code, accepted, _ = self.write("/action-preview", {"instruction": "Turn the lamp on"})
        self.assertEqual(code, 202)
        result = self.operation(accepted)["result"]
        self.assertTrue(result["actions"][0]["dispatch_only"], result)
        self.assertEqual(model.requests[-1][2]["actions"][0]["prompt"], "Use true to turn the lamp on")
        bus = self.server.bridge.topic_bus
        self.assertIsNone(bus.get_latest("legacy_lamp.command"))

        code, accepted, _ = self.write("/mode", {"mode": "execute"})
        self.assertEqual(code, 202)
        started = self.operation(accepted)
        self.assertEqual(started["state"], "succeeded", started)
        service = self.server.decision_service
        blocked = upper_batch(["Turn the lamp on", "Move the arm"])
        blocked["ex_session"] = service.goals.ex_session
        service.submit_instruction(parse_injection_batch(blocked))
        self.assertTrue(fixtures.wait_for(lambda: service.primitives.phase == "needs_input"), service.primitives.status())
        self.assertEqual(service.primitives.reason, "legacy_action_requires_final_position")
        self.assertIsNone(bus.get_latest("legacy_lamp.command"))
        raw = upper_batch(["Turn the lamp on"])
        raw["ex_session"] = service.goals.ex_session
        self.assertEqual(service.submit_instruction(parse_injection_batch(raw))["phase"], "injected")
        self.assertTrue(fixtures.wait_for(lambda: service.primitives.phase == "published"), service.primitives.status())
        self.assertEqual(bus.get_latest("legacy_lamp.command").payload["params"], legacy["params"])
        self.assertEqual(service.primitives.reason, "legacy_action_completion_unconfirmed")
        self.assertFalse(service.primitives.status()["task_success_verified"])
        self.assertFalse(self.server.bridge.handle_proposal({})["ok"])


class TextActionDispatchTests(unittest.TestCase):
    setUp = fixtures.DecisionServiceTests.setUp
    tearDown = fixtures.DecisionServiceTests.tearDown
    create = fixtures.DecisionServiceTests.create

    def inject(self, actions, *, legacy=None):
        backend = OpenAIJsonBackend()
        backend.bind_actions = Mock(return_value=actions)
        service = self.create(owners=("arm", "base"), backend=backend)
        prompts = ActionPrompts(service.catalog, Path(self.tmp.name))
        prompts.legacy = legacy
        service.configure_text_actions(prompts)
        raw = upper_batch(["Move the arm 3 meters, then move the base 4 meters"])
        raw["ex_session"] = service.goals.ex_session
        return service.submit_instruction(parse_injection_batch(raw))

    def wait_command(self, owner):
        self.assertTrue(fixtures.wait_for(lambda: self.plugins[owner].commands), self.service.status())
        command = self.plugins[owner].commands[0].to_dict()
        self.assertTrue(fixtures.wait_for(lambda: self.ledger.get(command["command_id"]).result(1).status == "accepted"))
        return command

    def test_runs_across_owners_in_order_after_proven_success(self):
        self.assertEqual(self.inject([move("arm", 3), move("base", 4)])["phase"], "injected")
        first = self.wait_command("arm")
        self.assertEqual(first["params"], {"meters": 3})
        self.assertFalse(self.plugins["base"].commands)
        self.dispatcher.report(first["command_id"], OwnerBinding("arm", 1), "succeeded").result(1)
        second = self.wait_command("base")
        self.assertEqual(second["params"], {"meters": 4})
        self.dispatcher.report(second["command_id"], OwnerBinding("base", 1), "succeeded").result(1)
        self.assertTrue(fixtures.wait_for(lambda: self.service.primitives.phase == "completed"), self.service.status())
        self.assertEqual([r["action_index"] for r in self.service.primitives.status()["steps"]], [0, 1])
        self.assertEqual(self.service.backend.bind_actions.call_count, 1)

    def test_second_action_retries_without_repeating_the_first(self):
        self.assertEqual(self.inject([move("arm", 3), move("base", 4)])["phase"], "injected")
        first = self.wait_command("arm")
        self.dispatcher.report(first["command_id"], OwnerBinding("arm", 1), "succeeded").result(1)
        second = self.wait_command("base")
        report_model = self.service.backend.request_step_json = Mock(return_value={
            "summary": "The base stopped without completing the motion. The arm step finished earlier."})
        for n in range(1, 4):
            self.assertTrue(fixtures.wait_for(lambda: len(self.plugins["base"].commands) == n, timeout=5), self.service.status())
            current = self.plugins["base"].commands[-1]
            self.assertEqual(current.goal_id, second["goal_id"])
            self.assertTrue(fixtures.wait_for(lambda: self.ledger.get(current.command_id).result(1).status == "accepted"))
            self.dispatcher.report(current.command_id, OwnerBinding("base", 1), "unknown").result(1)
        self.assertTrue(fixtures.wait_for(lambda: self.service.primitives.phase == "failed", timeout=5), self.service.status())
        plan = self.service.primitives.status()
        self.assertEqual(plan["reason"], "action_replan_required")
        report = plan["steps"][-1]["action_recovery"]
        self.assertEqual(report["retry_count"], 2)
        self.assertEqual(report["completed_substeps"], [{"index": 0, "action_id": first["action_id"]}])
        self.assertEqual(report["robot_state"]["summary"], report_model.return_value["summary"])
        report_model.assert_called_once()
        self.assertIn("English only", report_model.call_args.args[0][0]["content"])
        self.assertEqual(len(self.plugins["arm"].commands), 1)
        self.assertEqual(self.service.backend.bind_actions.call_count, 1)

    def test_invalid_second_action_rejects_entire_segment(self):
        result = self.inject([move("arm", 3), move("base", -1)])
        self.assertEqual(result, {"phase": "rejected", "detail": "model_parameter_schema_invalid"})
        self.assertFalse(self.ledger.list_commands().result(1))

    def test_stop_does_not_start_the_second_action(self):
        self.assertEqual(self.inject([move("arm", 3), move("base", 4)])["phase"], "injected")
        self.wait_command("arm")
        self.service.request_stop("operator")
        self.assertTrue(fixtures.wait_for(lambda: self.service.primitives.phase == "canceled"))
        self.assertFalse(self.plugins["base"].commands)

    def test_only_terminal_legacy_publish_follows_a_proven_sdk_action(self):
        published = []
        legacy_action = {"action_id": "lamp.set.v1", "params": {"on": True}}
        adapter = SimpleNamespace(
            text_topic_actions=lambda: [{"owner": "lamp", "description": "Set the lamp",
                "action_id": "lamp.set.v1", "command_topic": "lamp.command", "available": True,
                "schema": {"type": "object", "properties": {"on": {"type": "boolean"}}, "required": ["on"]}}],
            prepare_terminal_topic=lambda binding: lambda: lambda: published.append(binding["params"]),
        )
        self.assertEqual(self.inject([move("arm", 3), legacy_action], legacy=adapter)["phase"], "injected")
        first = self.wait_command("arm")
        self.assertEqual(published, [])
        self.dispatcher.report(first["command_id"], OwnerBinding("arm", 1), "succeeded").result(1)
        self.assertTrue(fixtures.wait_for(lambda: published), self.service.primitives.status())
        self.assertEqual(published, [{"on": True}])
        self.assertEqual([row["state"] for row in self.service.primitives.status()["steps"]], ["succeeded", "published"])


@unittest.skipUnless(control.B09_AVAILABLE, control.B09_REASON)
class TextControlCrossEndTests(unittest.TestCase):
    setUp = control.UpperControlCrossEndTests.setUp
    _teardown = control.UpperControlCrossEndTests._teardown
    start_control = control.UpperControlCrossEndTests.start_control
    call = control.UpperControlCrossEndTests.call
    assert_no_execution = control.UpperControlCrossEndTests.assert_no_execution

    def _make_backend(self):
        from astrbot_ex.core.decision.backends.openai_json import OpenAIJsonConfig
        self.model = ModelServer([move("arm", 3), move("arm", 4)])
        self.addCleanup(self.model.close)
        return OpenAIJsonBackend(OpenAIJsonConfig(base_url=self.model.url))

    def test_existing_control_channel_transmits_text_once_and_reports_order(self):
        self.service.configure_text_actions(ActionPrompts(self.service.catalog, Path(self.tmp.name)))
        peer = self.start_control()
        text = "移动三米，再移动四米"
        payload = upper_batch([text])
        response, _ = self.call(peer, control.METHOD_INJECT, payload)
        self.assertEqual(response["phase"], "injected", response)
        replay, _ = self.call(peer, control.METHOD_INJECT, payload)
        self.assertTrue(replay["duplicate"])
        self.assertEqual([request[2]["instruction"] for request in self.model.requests], [text])
        self.assertTrue(fixtures.wait_for(lambda: self.service.primitives.phase == "bound"))
        status, _ = self.call(peer, control.METHOD_PRIMITIVES, {})
        rows = status["primitives"]["steps"]
        self.assertEqual([row["binding"]["params"]["meters"] for row in rows], [3, 4])
        self.assert_no_execution()
