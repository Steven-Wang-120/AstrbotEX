import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from astrbot_ex.core.api_server import build_server
from astrbot_ex.core.decision.backends.openai_json import BindingError
from astrbot_ex.core.decision.config import DecisionConfigStore
from astrbot_ex.core.decision.session_mode import SessionMode
from astrbot_ex.jetmax_language.joint_preflight import JointPreflight
from tests.test_text_actions import install_legacy_plugin


class JointTests(unittest.TestCase):
    def test_current_observation_and_multi_action_origin(self):
        frame = {"source_id": "axis", "age_ms": 0, "health": {"status": "ok"},
                 "data": {"phase": "idle", "control_enabled": True, "position_raw": 500}}
        a = JointPreflight({"move": {"source": "axis", "max_age_ms": 250, "tolerance_raw": 5}}, lambda _: [frame])
        choice = {"action_id": "move", "schema": {"properties": {"target_raw": {"minimum": 0, "maximum": 1000}}}}
        bindings = [{"action_id": "move", "params": {"target_raw": v}} for v in (550,500)]
        a.bind(bindings, a.prepare([choice]))
        self.assertEqual([b["expected_joint_start_raw"] for b in bindings], [500,550])
        a.check(bindings[0])
        with self.assertRaisesRegex(BindingError, "joint_start_changed"):
            a.check(bindings[1])
        frame["data"]["position_raw"] = 555
        a.check(bindings[1])
        for age in (251, -1, None):
            frame["age_ms"] = age
            with self.assertRaisesRegex(BindingError, "joint_start_feedback_unavailable"):
                a.check(bindings[1])
        with self.assertRaisesRegex(BindingError, "joint_planning_feedback_unavailable"):
            a.bind(bindings, a.prepare([choice]))
        a.check({"action_id":"unrelated"})

    def test_adapter_is_optional_but_invalid_existing_profile_is_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            self.assertIsNone(JointPreflight.from_profile(root, None))
            profile = root / "profiles/default/joint_planning.json"
            profile.parent.mkdir(parents=True)
            profile.write_text('{"a":{"source":"s","max_age_ms":250,"tolerance_raw":-1}}')
            with self.assertRaisesRegex(ValueError, "invalid_joint_planning_profile"):
                JointPreflight.from_profile(root, None)


class RestartModeTests(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name)
        env = patch.dict(os.environ, {"ASTRBOTEX_DATA_DIR": t.name, "ASTRBOTEX_STT_ENABLED": "",
                                      "ASTRBOTEX_TTS_ENABLED": ""})
        env.start()
        self.addCleanup(env.stop)
        store = DecisionConfigStore(self.root, "before")
        config = dict(store.saved, backend="openai_json")
        store.save(config, store.revision, "before")
        self.checkpoint = SessionMode(self.root)

    def boot(self):
        return build_server("127.0.0.1", 0, 10)

    def test_loads_saved_backend_and_restores_shadow_without_an_old_goal(self):
        first = self.boot()
        try:
            self.assertEqual(type(first.decision_service.backend).__name__, "OpenAIJsonBackend")
            self.assertEqual(first.decision_service.mode, "disabled")
            first.decision_service.set_mode("shadow")
        finally:
            first.server_close()
        with self.boot() as second:
            self.assertEqual(second.decision_service.mode, "shadow", second.decision_management._activation_error)
            self.assertIsNone(second.decision_service.goals.active)
            self.assertEqual(second.action_ledger.list_commands().result(3), ())

    def test_execute_restore_and_explicit_disable_survive_separate_restarts(self):
        with self.boot() as first:
            install_legacy_plugin(first, self.root)
            management = first.decision_management
            response = management._submit("mode", lambda op: management._mode(op,"execute",management.store.saved),mode="execute")
            op = management._operations[response["operation_id"]]
            op["_future"].result(5)
            self.assertEqual(op["state"], "succeeded", op.get("error_code"))
        self.assertEqual(self.checkpoint.read(), "execute")
        with self.boot() as second:
            self.assertEqual(second.decision_service.mode, "execute", second.decision_management._activation_error)
            self.assertTrue(second.decision_management._running())
            self.assertEqual(second.action_ledger.list_commands().result(3), ())
            second.decision_service.management_stop("operator")
        with self.boot() as third:
            self.assertEqual(third.decision_service.mode, "disabled")
            self.assertEqual(type(third.decision_service.backend).__name__, "OpenAIJsonBackend")

    def test_bad_checkpoint_and_unavailable_catalog_never_admit_motion(self):
        self.checkpoint.path.parent.mkdir(parents=True,exist_ok=True)
        self.checkpoint.path.write_text("garbled")
        with self.boot() as failed:
            self.assertEqual(failed.decision_service.mode,"disabled")
            self.assertEqual(failed.decision_management._activation_error,"mode_checkpoint_unavailable")
        self.checkpoint.write("execute")
        with self.boot() as failed:
            self.assertEqual(failed.decision_service.mode,"disabled")
            self.assertEqual(failed.decision_management._activation_error,"no_available_actions")
            self.assertEqual(type(failed.decision_service.backend).__name__, "OpenAIJsonBackend")
            self.assertEqual(failed.action_ledger.list_commands().result(3), ())
