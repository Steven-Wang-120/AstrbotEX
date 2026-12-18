"""Persist model identity as (source, model); never accept a secret reference from the UI."""
import copy
import http.client
import json
import re
import time
import uuid
from contextlib import closing

from .backends.connection import bearer_headers, endpoint, open_connection, service_url
from .config import ManagementError, SECRET_KEYS
from .backends.openai_json import REASONING_EFFORTS

MS = 20000
MODES = ("decision", "llm")
MODE = {"jev": "decision", "laya": "decision", "openai_json": "llm"}
NAMES = {"jev": "Jev", "laya": "Laya", "openai_json": "LLM"}
MAX_SOURCES = 32
MAX_MODELS = 32


def reject(code="invalid_router_request"):
    raise ManagementError(code, 400)


def model_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[!-~]{1,200}", value):
        reject("invalid_model_id")
    return value


def layout(store, cfg):
    defaults = store.defaults()
    def configured(kind):
        return (cfg["backend"] == kind or bool(cfg[SECRET_KEYS[kind]]) or
                cfg[kind] != defaults[kind])

    if "model_router" in cfg:
        data = copy.deepcopy(cfg["model_router"])
        used = {r["source"] for rows in data["queues"].values() for r in rows}
        def placeholder(s):
            typ = s["kind"]
            conn = defaults[typ]["service_connection"]
            return (typ in ("jev", "laya") and s["id"] not in used and not configured(typ)
                    and s == {"id": typ, "kind": typ, "name": NAMES[typ], "legacy": True,
                              "url": conn["base_url"], "auth": conn["auth_mode"], "ref": None})
        data["sources"] = [s for s in data["sources"] if not placeholder(s)]
        return data
    # Preserve an existing choice even when the device cannot reach the provider.
    current = cfg["backend"]
    data = {"mode": MODE.get(current, "decision"), "direct": current == "structured",
            "sources": [], "queues": {m: [] for m in MODES}}
    for typ in sorted(MODE, key=lambda typ: typ != current):
        conn = cfg[typ]["service_connection"]
        if not configured(typ):
            continue
        data["sources"].append({"id": typ, "kind": typ, "name": NAMES[typ],
                                "url": conn["base_url"], "ref": cfg[SECRET_KEYS[typ]],
                                "auth": conn["auth_mode"], "legacy": True})
        if typ == "openai_json":
            data["sources"][-1].update(reasoning_effort=cfg[typ].get("reasoning_effort", "default"),
                                       deadline_ms=cfg[typ]["deadline_ms"])
        if typ == "laya" and conn.get("mode") == "owned":
            data["sources"][-1]["owned"] = copy.deepcopy(cfg["laya"].get("deployment"))
        data["queues"][MODE[typ]].append({"source": typ, "model": conn["model"]})
    return data


def source(data, sid):
    for s in data["sources"]:
        if s["id"] == sid:
            return s
    raise ManagementError("unknown_source", 404)


def compatible(kind, model):
    if kind == "jev":
        from .backends.jev import supports_model
        return supports_model(model)
    if kind == "laya":
        from .backends.laya import PINNED_MODEL
        return model == PINNED_MODEL
    return True


def service_root(kind, url):
    # SystemOne adapters append /v1/systemone themselves; accept either URL spelling.
    url = url.rstrip("/")
    return url[:-3] if kind in ("jev", "laya") and service_url(url).path.endswith("/v1") else url


def public(store, cfg):
    data = layout(store, cfg)
    for s in data["sources"]:
        s["has_key"] = bool(s.pop("ref"))
        s.pop("legacy", None)
        s.pop("owned", None)
    return data


def select_config(cfg, s, model):
    cfg = copy.deepcopy(cfg)
    cfg.pop("model_router", None)
    kind = cfg["backend"] = s["kind"]
    cfg[SECRET_KEYS[kind]] = s["ref"]
    if kind == "openai_json":
        cfg[kind].update(reasoning_effort=s.get("reasoning_effort", "default"),
                         deadline_ms=s.get("deadline_ms", MS))
    conn = cfg[kind]["service_connection"]
    if kind == "laya":
        conn["mode"] = "owned" if "owned" in s else "external"
        cfg[kind]["deployment"] = copy.deepcopy(s.get("owned"))
    conn.update(base_url=service_root(kind, s["url"]), model=model, auth_mode=s["auth"])
    return cfg


def owned_config(cfg):
    data = cfg.get("model_router")
    if data is None:
        return cfg if cfg["backend"] == "laya" and cfg["laya"]["service_connection"]["mode"] == "owned" else None
    if data["mode"] == "decision" and not data["direct"]:
        for row in data["queues"]["decision"]:
            s = source(data, row["source"])
            if "owned" in s:
                return select_config(cfg, s, row["model"])
    return None


def validate_inference(kind, settings):
    if not ({"reasoning_effort", "deadline_ms"} & settings.keys()):
        return
    deadline = settings.get("deadline_ms", MS)
    if (kind != "openai_json" or settings.get("reasoning_effort", "default") not in REASONING_EFFORTS
            or type(deadline) is not int or not 100 <= deadline <= 120000):
        reject("invalid_inference_options")


def validate_layout(store, data):
    if (not isinstance(data, dict) or set(data) != {"mode","direct","sources","queues"} or
            data["mode"] not in MODES or type(data["direct"]) is not bool or
            not isinstance(data["sources"], list) or len(data["sources"]) > MAX_SOURCES or
            not isinstance(data["queues"], dict) or set(data["queues"]) != set(MODES)):
        reject("invalid_model_router")
    ids = {}
    for s in data["sources"]:
        basic = {"id","kind","name","url","auth","ref"}
        if (not isinstance(s, dict) or not basic <= set(s) <= basic | {"legacy","owned","reasoning_effort","deadline_ms"} or
                s["kind"] not in MODE or not isinstance(s["id"], str) or
                not re.fullmatch(r"[a-z0-9_]{1,64}", s["id"]) or s["id"] in ids or
                not isinstance(s["name"], str) or not 1 <= len(s["name"].strip()) <= 80 or
                s["auth"] not in ("none","bearer") or "owned" in s and s["id"] != "laya"):
            reject("invalid_model_source")
        validate_inference(s["kind"], s)
        service_url(s["url"])
        if s["ref"] is not None:
            store.secrets._path(s["ref"])
            if not s["ref"].startswith(s["kind"] + "-"):
                reject("invalid_secret_provider")
        ids[s["id"]] = s
    for mode, rows in data["queues"].items():
        if not isinstance(rows, list) or len(rows) > MAX_MODELS:
            reject("invalid_model_queue")
        seen = set()
        for row in rows:
            if (not isinstance(row, dict) or set(row) != {"source","model"} or
                    row["source"] not in ids or MODE[ids[row["source"]]["kind"]] != mode):
                reject("invalid_model_queue")
            entry = (row["source"], model_id(row["model"]))
            if entry in seen:
                reject("duplicate_or_full_queue")
            seen.add(entry)


def project(cfg, data):
    name = data["mode"]
    rows = data["queues"][name]
    if name == "decision" and data["direct"]:
        cfg["backend"] = "structured"
    elif rows:
        first = rows[0]
        cfg = select_config(cfg, source(data, first["source"]), first["model"])
    else:
        cfg["backend"] = "mock"
    cfg["model_router"] = data
    return cfg


def mutate(store, body):
    with store._lock:
        store.check(body.get("expected_revision"), body.get("ex_session"))
        cfg = copy.deepcopy(store.saved)
        data = layout(store, cfg)
        args = dict(body)
        for k in ("expected_revision", "ex_session"):
            args.pop(k, None)
        op = args.pop("op", None)
        created = None
        retired = None
        if op == "mode" and set(args) == {"mode"} and args["mode"] in MODES:
            data["mode"] = args["mode"]
        elif op == "direct" and set(args) == {"enabled"} and type(args["enabled"]) is bool:
            data["direct"] = args["enabled"]
        elif op in ("source", "edit") and set(args) - {"reasoning_effort","deadline_ms"} == ({"kind", "name", "url", "key"} if op == "source" else {"id", "name", "url", "key"}):
            new = op == "source"
            if new and len(data["sources"]) >= MAX_SOURCES:
                reject("too_many_sources")
            s = {} if new else source(data, args["id"])
            typ = args["kind"] if new else s["kind"]
            validate_inference(typ, args)
            for field in ("reasoning_effort", "deadline_ms"):
                if field in args:
                    s[field] = args[field]
            if typ not in MODE or not isinstance(args["name"], str) or not 1 <= len(args["name"].strip()) <= 80:
                reject()
            url = args["url"]
            service_url(url)
            url = url.rstrip("/")
            key = args["key"]
            if not isinstance(key, str):
                reject()
            if not new and s["url"] != url and s["ref"] and not key:
                reject("new_url_requires_new_key")
            if not new and "owned" in s and typ == "laya" and s["url"] != url:
                reject("owned_requires_loopback")
            if typ == "jev" and not key and not s.get("ref"):
                reject("missing_or_invalid_secret")
            if key:
                created = store.secrets.create(key, provider=typ)
                retired = s.get("ref")
            s.update(id=s.get("id") or uuid.uuid4().hex, kind=typ, name=args["name"].strip(),
                     url=url, ref=created or s.get("ref"), auth="bearer" if (created or s.get("ref") or typ == "jev") else "none")
            if new:
                data["sources"].append(s)
            else:
                s.pop("legacy", None)
        elif op == "delete" and set(args) == {"id"}:
            s = source(data, args["id"])
            if any(row["source"] == s["id"] for queue in data["queues"].values() for row in queue):
                reject("source_in_use")
            data["sources"].remove(s)
            retired = s["ref"]
        elif op in ("add", "remove", "up", "down") and set(args) == {"source", "model"}:
            s = source(data, args["source"])
            model = model_id(args["model"])
            if op == "add" and not compatible(s["kind"], model):
                reject("unsupported_model")
            row = {"source": s["id"], "model": model}
            queue = data["queues"][MODE[s["kind"]]]
            if op == "add":
                if row in queue or len(queue) >= MAX_MODELS:
                    reject("duplicate_or_full_queue")
                queue.append(row)
            else:
                if row not in queue:
                    reject("model_not_in_queue")
                i = queue.index(row)
                if op == "remove":
                    queue.pop(i)
                else:
                    j = i + (1 if op == "down" else -1)
                    if not 0 <= j < len(queue):
                        reject("invalid_rank")
                    queue[i], queue[j] = queue[j], queue[i]
        else:
            reject()
        try:
            if retired:
                for kind, ref_field in SECRET_KEYS.items():
                    if cfg[ref_field] == retired:
                        cfg[ref_field] = created
                        if created:
                            cfg[kind]["service_connection"].update(base_url=s["url"], auth_mode=s["auth"])
            value = project(cfg, data)
            store.validate(value, allow_reference=True)
            store._publish(value, store.revision + 1)
        except Exception:
            if created and not store.storage_uncertain:
                store.secrets.remove(created)
            raise
        if retired and retired not in [s["ref"] for s in data["sources"]] and retired not in [value[k] for k in SECRET_KEYS.values()]:
            store.secrets.remove(retired)
        return s["id"] if op in ("source", "edit") else None


def catalog_json(url, path, auth, key, deadline):
    try:
        headers = bearer_headers(auth, lambda: key)
    except ValueError:
        reject("missing_or_invalid_secret")
    def remaining():
        sec = deadline - time.monotonic()
        if sec <= 0:
            raise TimeoutError
        return sec
    try:
        with closing(open_connection(url, remaining())) as conn:
            conn.connect()
            sock = conn.sock
            sock.settimeout(remaining())
            conn.request("GET", endpoint(url, path), headers=headers)
            sock.settimeout(remaining())
            with conn.getresponse() as res:
                if res.status != 200:
                    raise ManagementError("http_" + str(res.status), 502)
                buf = bytearray()
                while not res.isclosed() and len(buf) <= 2**20:
                    sock.settimeout(remaining())
                    chunk = res.read1(65536)
                    if not chunk:
                        break
                    buf.extend(chunk)
                if len(buf) > 2**20:
                    reject("catalog_too_large")
                return json.loads(buf)
    except TimeoutError:
        raise ManagementError("deadline_exceeded", 504) from None
    except (OSError, http.client.HTTPException):
        raise ManagementError("transport_failure", 502) from None
    except (KeyError, ValueError, TypeError):
        raise ManagementError("invalid_model_catalog", 502) from None


def discover(s, key, *, deadline=None):
    kind = s["kind"]
    path = {"jev": "/v1/models", "laya": "/health", "openai_json": "/models"}[kind]
    raw = catalog_json(service_root(kind, s["url"]), path, s["auth"], key,
                       deadline if deadline is not None else time.monotonic() + MS / 1000)
    if not isinstance(raw, dict):
        raise ManagementError("invalid_model_catalog", 502)
    if kind == "laya":
        from .backends.laya import BUNDLE_SHA, PINNED_MODEL, LayaBackendError, validate_health
        try:
            validate_health(raw, PINNED_MODEL, BUNDLE_SHA)
        except LayaBackendError as exc:
            raise ManagementError(exc.code, 502) from None
        return [m for m in raw["loaded"] if compatible(kind, m)]
    if kind == "jev" and "models" not in raw and isinstance(raw.get("data"), list):
        raise ManagementError("llm_catalog_in_decision", 422)
    field, name = ("models", "name") if kind == "jev" else ("data", "id")
    rows = raw.get(field)
    if not isinstance(rows, list) or len(rows) > 4096:
        raise ManagementError("invalid_model_catalog", 502)
    names = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get(name), str) or not re.fullmatch(r"[!-~]{1,200}", row[name]):
            raise ManagementError("invalid_model_catalog", 502)
        if compatible(kind, row[name]):
            names.append(row[name])
    if rows and not names:
        raise ManagementError("no_compatible_model", 422)
    return list(dict.fromkeys(names))


def detect_decision(url, key):
    try:
        service_url(url)
    except ValueError:
        reject("invalid_service_url")
    deadline = time.monotonic() + MS / 1000
    s = {"url": url, "auth": "bearer" if key else "none", "kind": "jev"}
    try:
        models = discover(s, key, deadline=deadline)
    except ManagementError as exc:
        if exc.code not in {"http_404", "http_405"}:
            raise
    else:
        if not key:
            reject("missing_or_invalid_secret")
        return "jev", models
    s["kind"] = "laya"
    try:
        return "laya", discover(s, key, deadline=deadline)
    except ManagementError as exc:
        if exc.code in {"http_404", "http_405"}:
            raise ManagementError("decision_catalog_missing", 422) from None
        raise


def latency(ok, elapsed, error):
    if not ok:
        return "timeout" if error == "deadline_exceeded" else "error"
    return "fast" if elapsed < 1500 else "available" if elapsed < 5000 else "slow"
