import base64
import copy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import time
import pytest
from astrbot_ex.core.decision.backends.openai_json import OpenAIJsonBackend, OpenAIJsonConfig
from astrbot_ex.core.local_plugins import LocalPluginManager
from astrbot_ex.jetmax_language.binder import JetMaxBinder
from astrbot_ex.jetmax_language.registry import Registry
from .test_binding import ARM, PARAMS, TEXT, CONTROL, context
from .test_search import jpeg


@pytest.fixture
def model_http():
    bodies=[]
    response_gate=threading.Event()
    response_gate.set()
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            bodies.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            response_gate.wait(.6)
            content=json.dumps({"state":"candidate","action":{"action_id":ARM,"params":PARAMS}})
            raw=json.dumps({"choices":[{"finish_reason":"stop","message":{"role":"assistant","content":content}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Length",str(len(raw)))
            self.end_headers()
            try:
                self.wfile.write(raw)
            except BrokenPipeError:
                pass
        def log_message(self,*args):
            pass
    server=ThreadingHTTPServer(("127.0.0.1",0),Handler)
    worker=threading.Thread(target=server.serve_forever,daemon=True)
    worker.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1",bodies,response_gate
    finally:
        response_gate.set()
        server.shutdown()
        server.server_close()
        worker.join()


@pytest.mark.parametrize("fmt",["json_object","json_schema"])
@pytest.mark.parametrize("count",[0,1,2])
def test_model_request_body(tmp_path,model_http,fmt,count):
    url,bodies,_=model_http
    images={f"camera{i+1}":jpeg(i+1) for i in range(count)}
    cat,obs,reading,_=context(tmp_path,images)
    model=OpenAIJsonBackend(OpenAIJsonConfig(base_url=url,model="Qwen/Qwen3-VL-8B-Instruct",response_format=fmt))
    result=JetMaxBinder(cat,model,asset_store=obs).bind(TEXT,reading)
    assert result["state"]=="bound",result
    body,=bodies
    assert body["response_format"]["type"]==fmt
    parts=body["messages"][1]["content"]
    raws=[base64.b64decode(p["image_url"]["url"].split(",")[1]) for p in parts if p["type"]=="image_url"]
    assert raws==list(images.values())


def test_model_deadline(tmp_path,model_http):
    url,bodies,gate=model_http
    gate.clear()
    cat,obs,reading,_=context(tmp_path)
    model=OpenAIJsonBackend(OpenAIJsonConfig(base_url=url,model="Qwen/Qwen3-VL-8B-Instruct",deadline_ms=100))
    started=time.monotonic()
    result=JetMaxBinder(cat,model,asset_store=obs).bind(TEXT,reading)
    assert result["state"]!="bound" and "deadline" in result["reason"]
    assert time.monotonic()-started < .55 and len(bodies)==1


def test_all_manifests_load_through_installer_and_detect_port_drift():
    manager=LocalPluginManager.__new__(LocalPluginManager)
    sources=[]
    for path in sorted((CONTROL/"plugins/control").glob("*/plugin.json")):
        if path.parent.name.startswith("jetmax_"):
            sources.append(manager._load_manifest(path.parent).action_manifest_v2)
    cat=Registry.load(manifests=sources).freeze()
    assert len(cat.actions)==12 and sum(a["manifest_verified"] for a in cat.actions.values())==11
    assert cat.actions["jetmax_navigation.dock_station.v1"]["manifest_reason"]=="b07_docking_interface_unresolved"
    joint=json.loads((CONTROL/"plugins/control/jetmax_joint/plugin.json").read_text())
    next(p for p in joint["ros2"]["ports"] if p["id"]=="arm_base_move")["default_topic"]="/elsewhere"
    changed=Registry.load(manifests=[joint]).freeze()
    assert changed.actions[ARM]["manifest_reason"]=="registry_manifest_mismatch"
    assert changed.actions["jetmax_joint.arm_elbow.move_raw.v1"]["manifest_verified"]


@pytest.mark.parametrize("effort", ["default", "none", "minimal", "low", "medium", "high", "xhigh"])
def test_configured_external_model_binding(tmp_path, model_http, effort):
    url, bodies, _ = model_http
    cat, obs, reading, _ = context(tmp_path)
    backend = OpenAIJsonBackend(OpenAIJsonConfig(base_url=url, model="provider/external-vlm",
                                                 reasoning_effort=effort, deadline_ms=60000))
    result = JetMaxBinder(cat, backend, asset_store=obs).bind(TEXT, reading)
    assert result["state"] == "bound", result
    body, = bodies
    assert body["model"] == "provider/external-vlm"
    if effort == "default":
        assert "reasoning_effort" not in body
    else:
        assert body["reasoning_effort"] == effort and "temperature" not in body


@pytest.mark.parametrize("bad", ["auto", "HIGH", True, 3, None, {}, []])
def test_reject_invalid_reasoning_effort(bad):
    with pytest.raises(ValueError):
        OpenAIJsonConfig(reasoning_effort=bad)
