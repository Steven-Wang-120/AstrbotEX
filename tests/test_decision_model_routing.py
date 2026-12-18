import copy
import json
import threading
import tempfile
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from astrbot_ex.core.decision import routing
from astrbot_ex.core.decision.config import DecisionConfigStore
from astrbot_ex.core.decision.backends.openai_json import BindingError
from astrbot_ex.core.decision.ranked_backend import RankedBackend
from tests.test_decision_management_http import ManagementHTTPFixture


class Models(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def reply(self, code, value):
        raw = json.dumps(value).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        self.server.reads.append((self.path, self.headers.get("Authorization")))
        if self.path in self.server.responses:
            return self.reply(*self.server.responses[self.path])
        if self.path != "/v1/models":
            return self.reply(404, {})
        self.reply(200, {"data": [{"id": "deepseek-flash"}, {"id": "shared-model"}]})

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.calls.append((payload["model"], self.headers.get("Authorization")))
        self.reply(200, {"choices": [{"finish_reason": "stop", "message": {
            "role": "assistant", "content": "{\"actions\":[]}"}}]})


class ModelRoutingHTTP(ManagementHTTPFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.provider = ThreadingHTTPServer(("127.0.0.1", 0), Models)
        self.provider.calls = []
        self.provider.reads = []
        self.provider.responses = {}
        self.worker = threading.Thread(target=self.provider.serve_forever, daemon=True)
        self.worker.start()
        self.url = f"http://127.0.0.1:{self.provider.server_port}/v1"
        self.addCleanup(self.provider.server_close)
        self.addCleanup(self.provider.shutdown)

    def change(self, op, **fields):
        code, out, _ = self.write("/router", dict(op=op, **fields))
        self.assertEqual(code, 200, out)
        return out

    def test_openai_source_keeps_effort_and_deadline(self):
        self.change("mode", mode="llm")
        row = self.change("source", name="Picker", kind="openai_json", url=self.url, key="",
                          reasoning_effort="high", deadline_ms=45000)
        self.change("add", source=row["source_id"], model="example")
        store = DecisionConfigStore(self.root, "reload")
        cfg = store.saved["openai_json"]
        self.assertEqual((cfg["reasoning_effort"], cfg["deadline_ms"]), ("high", 45000))
        backend = self.server.decision_management._make_backend(store.saved)
        self.addCleanup(backend.close)
        self.assertEqual((backend.config.reasoning_effort, backend.config.deadline_ms), ("high", 45000))
        self.assertEqual(self.write("/router", dict(op="edit", id=row["source_id"], name="Picker",
                                                   url=self.url, key="", reasoning_effort="bogus"))[0], 400)

    def test_discovery_probe_order_reload_and_mode_isolation(self):
        self.change("mode", mode="llm")
        keys = ["test-secret-one", "test-secret-two"]
        ids = []
        for i, k in enumerate(keys):
            result = self.change("source", kind="openai_json", name=f"兼容 {i}", url=self.url, key=k)
            sid = result["source_id"]
            self.assertNotIn(k, json.dumps(result))
            self.assertEqual(self.write("/router/models", {"source": sid})[1]["models"][0], "deepseek-flash")
            ids.append(sid)
            self.change("add", source=sid, model="deepseek-flash")
        stale = self.get_config()
        order = self.change("up", source=ids[1], model="deepseek-flash")
        self.assertEqual(order["router"]["queues"]["llm"][0]["source"], ids[1])
        self.assertEqual(self.write("/router", {"op": "mode", "mode": "decision"}, version=stale)[0], 409)
        result = self.write("/router/probe", {"source": ids[1], "model": "shared-model"})[1]
        self.assertEqual(result["grade"], "fast", result)
        self.assertEqual(self.provider.calls, [("shared-model", "Bearer " + keys[1])])
        self.assertEqual(self.get_config()["saved"]["openai_json"]["service_connection"]["model"], "deepseek-flash")
        self.change("mode", mode="decision")
        laya = self.change("source", name="local", kind="laya", url=self.url, key="")["source_id"]
        self.change("add", source=laya, model="typed-decisions")
        self.change("direct", enabled=True)
        self.assertEqual(self.get_config()["saved"]["backend"], "structured")
        self.change("direct", enabled=False)
        self.assertEqual(self.get_config()["saved"]["backend"], "laya")
        self.change("mode", mode="llm")
        reloaded = DecisionConfigStore(self.root, "after-restart")
        public = routing.public(reloaded, reloaded.saved)
        self.assertEqual([x["source"] for x in public["queues"]["llm"]], ids[::-1])
        self.assertEqual(public["queues"]["decision"][0]["source"], laya)
        self.assertNotIn(keys[0], reloaded.path.read_text(encoding="utf-8"))
        self.assertEqual(self.write("/router", {"op": "edit", "id": ids[1], "url": "https://example.org",
                                               "name": "Changed", "key": ""})[0], 400)

    def test_default_and_persisted_unused_templates_are_hidden(self):
        store = self.server.decision_management.store
        cfg = copy.deepcopy(store.saved)
        data = routing.layout(store, cfg)
        self.assertEqual(data["sources"], [])
        def legacy(kind):
            conn = store.defaults()[kind]["service_connection"]
            return {"id": kind, "kind": kind, "url": conn["base_url"], "auth": conn["auth_mode"],
                    "legacy": True, "ref": None, "name": routing.NAMES[kind]}
        jev, laya = legacy("jev"), legacy("laya")
        data["sources"] = [jev, laya]
        cfg["model_router"] = data
        self.assertEqual(routing.public(store, cfg)["sources"], [])
        for changes in ({"name":"Mine"}, {"url":self.url}, {"legacy":False}, {"id":"explicit"},
                        {"ref":"jev-" + "1"*32}):
            kept = dict(jev, **changes)
            data["sources"] = [kept, laya]
            self.assertEqual(routing.layout(store, cfg)["sources"], [kept])
        data["sources"] = [jev, laya]
        data["queues"]["decision"] = [{"source":"laya", "model":"typed-decisions"}]
        self.assertEqual(routing.layout(store, cfg)["sources"], [laya])
        data["queues"]["decision"] = []
        store._publish(cfg, store.revision + 1)
        result = self.change("mode", mode="llm")
        self.assertEqual(result["router"]["sources"], [])
        self.assertEqual(DecisionConfigStore(self.root, "again").saved["model_router"]["sources"], [])
        self.assertEqual(self.provider.reads, [])

    def test_jev_discovers_service_names_and_uses_selected_version(self):
        self.provider.responses["/v1/models"] = (200, {"models":[{"name":"jev-2.41.7"}, {"name":"jev-preview"}], "count":2})
        d = self.change("connect", name="My service", url=self.url, key="fixture-api-key")
        self.assertEqual(d["discovered_models"], ["jev-2.41.7", "jev-preview"])
        s = d["router"]["sources"][0]
        self.assertNotIn("models", s)
        self.assertEqual((s["kind"], s["name"]), ("jev", "My service"))
        self.assertEqual(self.provider.reads, [("/v1/models","Bearer fixture-api-key")])
        self.change("add", source=s["id"], model="jev-2.41.7")
        cfg = self.server.decision_management.store.saved
        self.assertEqual(cfg["jev"]["service_connection"]["model"], "jev-2.41.7")
        self.assertEqual(cfg["jev"]["service_connection"]["base_url"], self.url[:-3])
        self.provider.responses["/v1/models"] = (403, {})
        self.assertEqual(self.write("/router/models", {"source":s["id"]})[1]["code"], "http_403")
        self.assertEqual(self.provider.reads[-1], ("/v1/models","Bearer fixture-api-key"))

    def test_laya_detects_health_and_checks_reported_loaded_checkpoint(self):
        from tests.test_laya_backend import health
        self.provider.responses.update({"/v1/models":(404,{}), "/health":(200,health())})
        d = self.change("connect", name="My local", url=self.url[:-3], key="")
        self.assertEqual(d["discovered_models"], ["typed-decisions"])
        s = d["router"]["sources"][0]
        self.assertEqual(s["kind"], "laya")
        self.assertEqual(self.provider.reads, [("/v1/models",None), ("/health",None)])
        self.provider.responses["/health"] = (200,health(loaded=[]))
        self.assertEqual(self.write("/router/models", {"source":s["id"]})[1]["code"],"checkpoint_not_loaded")
        self.provider.responses["/health"] = (200,health(revisions={"typed-decisions":"other"}))
        self.assertEqual(self.write("/router/models", {"source":s["id"]})[1]["code"],"revision_mismatch")

    def test_detection_failure_does_not_invent_a_source_or_retry_auth(self):
        for status, body, error in [(401, {}, "http_401"), (200, {"wrong": []},"invalid_model_catalog"),
                                    (200, {"data":[{"id":"flash"}]}, "llm_catalog_in_decision")]:
            self.provider.responses["/v1/models"] = (status, body)
            self.provider.reads.clear()
            result = self.write("/router", {"op":"connect", "name":"sample", "url":self.url, "key":"fixture-key"})[1]
            self.assertEqual(result["code"], error)
            self.assertEqual(self.provider.reads, [("/v1/models","Bearer fixture-key")])
        self.assertEqual(self.request("/api/v1/ex/decision/router")[1]["router"]["sources"], [])

    def test_installed_factory_uses_ranked_models_and_twenty_second_budget(self):
        self.change("mode", mode="llm")
        for model in ["sample-first", "sample-second"]:
            sid = self.change("source", kind="openai_json", name=model, url=self.url, key="key-for-" + model)["source_id"]
            self.change("add", source=sid, model=model)
        manager = self.server.decision_management
        backend = manager._make_backend(manager.store.saved)
        self.addCleanup(backend.close)
        self.assertEqual([child.config.deadline_ms for _, child in backend.members], [20000, 20000])
        with patch.object(backend.members[0][1], "bind_actions", side_effect=BindingError("deadline_exceeded")) as first:
            self.assertEqual(backend.bind_actions("no action", []), [])
            self.assertEqual(first.call_count, 3)
        self.assertEqual(self.provider.calls, [("sample-second", "Bearer key-for-sample-second")])
        self.assertEqual(backend.config.model, "sample-second")

    def test_legacy_selected_model_import(self):
        cfg = self.get_config()["saved"]
        cfg["backend"] = "openai_json"
        cfg["openai_json"]["service_connection"].update(model="deepseek-flash", base_url=self.url)
        self.assertEqual(self.write("/config", {"config": cfg})[0], 200)
        public = self.request("/api/v1/ex/decision/router")[1]["router"]
        self.assertEqual(public["mode"], "llm")
        self.assertEqual(public["queues"]["llm"], [{"source": "openai_json", "model": "deepseek-flash"}])


class RankedCalls(unittest.TestCase):
    def test_three_timeouts_then_restart_from_first_each_call(self):
        calls = []
        class Child:
            def __init__(self, n): self.n = n
            def bind_actions(self, *_):
                calls.append(self.n)
                if self.n == 1: raise BindingError("deadline_exceeded")
                return ["ok"]
        b = RankedBackend([({"source": str(n), "model": "m"}, Child(n)) for n in [1, 2]])
        for _ in range(2): self.assertEqual(b.bind_actions("text", []), ["ok"])
        self.assertEqual(calls, [1, 1, 1, 2] * 2)
        self.assertEqual(b.routing_status()["rank"], 2)

    def test_cancel_and_invalid_reply_do_not_fall_through(self):
        for code in ["invalid_model_reply", "canceled", "http_401"]:
            class A:
                def decide(self, _): raise BindingError(code)
            class B:
                def decide(self, _): raise AssertionError("unexpected fallback")
            with self.assertRaisesRegex(BindingError, code):
                RankedBackend([({}, A()), ({}, B())]).decide(None)

    def test_draining_origin_skips_alias_and_recovers_next_call(self):
        from types import SimpleNamespace
        calls = []
        class Child:
            transport_busy = False
            def __init__(self, name, url):
                self.name, self.config = name, SimpleNamespace(base_url=url)
            def decide(self, _):
                calls.append(self.name)
                if self.name == "primary" and len(calls) == 1:
                    self.transport_busy = True
                    raise BindingError("deadline_exceeded")
                return self.name
        a = Child("primary", "http://localhost:8001/v1")
        rows = [a, Child("alias", "http://127.0.0.1:8001/other"), Child("backup", "http://127.0.0.1:8002")]
        ranked = RankedBackend([({}, c) for c in rows])
        self.assertEqual(ranked.decide(None), "backup")
        self.assertEqual(ranked.decide(None), "backup")
        a.transport_busy = False
        self.assertEqual(ranked.decide(None), "primary")
        self.assertEqual(calls, ["primary", "backup", "backup", "primary"])

    def test_cancel_during_timeout_cannot_reach_backup(self):
        entered, release = threading.Event(), threading.Event()
        def first(_):
            entered.set()
            release.wait(2)
            raise BindingError("deadline_exceeded")
        from types import SimpleNamespace
        b = RankedBackend([({}, SimpleNamespace(decide=first)), ({}, SimpleNamespace(decide=lambda _: self.fail("fallback after cancel")))])
        outcome = []
        def invoke():
            try: b.decide(None)
            except BindingError as exc: outcome.append(exc.code)
        t = threading.Thread(target=invoke)
        t.start()
        try:
            self.assertTrue(entered.wait(1))
            b.cancel()
        finally:
            release.set(); t.join(2)
        self.assertEqual(outcome, ["canceled"])

    def test_probe_latency_boundaries(self):
        self.assertEqual([routing.latency(True, v, None) for v in [1499,1500,4999,5000]], ["fast","available","available","slow"])
        self.assertEqual(routing.latency(False, 20000, "deadline_exceeded"), "timeout")
        self.assertEqual(routing.latency(False, 30, "http_401"), "error")
