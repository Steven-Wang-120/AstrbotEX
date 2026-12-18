"""Management handlers share the existing authenticated, versioned decision boundary."""
import copy
import time
from . import routing
from .config import ManagementError
from .backends.openai_json import BindingError
from .ranked_backend import EndpointSlots, RankedBackend


def snapshot(m):
    with m._lock, m.store._lock:
        backend = m.service.backend
        return m.response(router=routing.public(m.store, m.store.saved),
                          active=getattr(backend, "routing_status", lambda: None)(),
                          runtime_mode=m.service.mode)


def handle(m, handler, path, body):
    if path == "/router":
        models = None
        if body.get("op") == "connect":
            if set(body) != {"op", "name", "url", "key", "expected_revision", "ex_session"}:
                routing.reject()
            with m._lock:
                m._check_write(body)
                m._idle()
                if routing.layout(m.store, m.store.saved)["mode"] != "decision":
                    routing.reject()
                if not isinstance(body["key"], str):
                    routing.reject("invalid_secret_value")
                if body["key"]:
                    m.store.secrets.remember(body["key"])
            if not m._model_slots.acquire(blocking=False):
                raise ManagementError("model_test_busy", 429)
            try:
                kind, models = routing.detect_decision(body["url"], body["key"])
            finally:
                m._model_slots.release()
            body = dict(body, op="source", kind=kind)
        with m._apply_serial, m._lock:
            m._idle()
            before = m.store.revision
            try:
                sid = routing.mutate(m.store, body)
            finally:
                if before != m.store.revision or m.store.storage_uncertain:
                    m.invalidate("configuration_saved")
            handler._send_json(dict(snapshot(m), source_id=sid, discovered_models=models))
        return
    extra = {"source"} if path == "/router/models" else {"source", "model"}
    if set(body) != {"ex_session", "expected_revision"} | extra:
        routing.reject()
    with m._lock, m.store._lock:
        m._check_write(body)
        cfg = copy.deepcopy(m.store.saved)
        data = routing.layout(m.store, cfg)
        s = routing.source(data, body["source"])
        key = m.store.secrets.read(s["ref"])
        version = m.versions()
    if not m._model_slots.acquire(blocking=False):
        raise ManagementError("model_test_busy", 429)
    try:
        if path == "/router/models":
            models = routing.discover(s, key)
            handler._send_json(dict(ok=True, models=models, **version))
        else:
            model = routing.model_id(body["model"])
            if not routing.compatible(s["kind"], model):
                routing.reject("unsupported_model")
            cfg = routing.select_config(cfg, s, model)
            if s["kind"] in {"jev", "laya"}:
                cfg[s["kind"]]["allow_live_http"] = True
            member = m._single_backend(cfg, probe=True, secret=key, ranked=True)
            start = time.monotonic()
            try:
                with m._endpoint_slots.acquire(member):
                    result = member.probe()
            except BindingError as exc:
                result = {"ok": False, "error_code": exc.code}
            finally:
                member.close()
            elapsed = round((time.monotonic() - start) * 1000)
            code = result.get("error_code")
            handler._send_json(dict(ok=True, latency_ms=elapsed, error=code, **version,
                                    grade=routing.latency(result["ok"], elapsed, code)))
    finally:
        m._model_slots.release()


def build(m, cfg, *, preview=False):
    data = cfg["model_router"]
    queue = data["queues"]["llm" if preview else data["mode"]]
    if not queue:
        raise ManagementError("empty_model_queue")
    members = []
    try:
        for row in queue:
            s = routing.source(data, row["source"])
            selected = routing.select_config(cfg, s, row["model"])
            instance = m._single_backend(selected, probe=preview, ranked=True)
            members.append((dict(row), instance))
        return RankedBackend(members, m._endpoint_slots)
    except Exception:
        for _, member in members:
            member.close()
        raise
