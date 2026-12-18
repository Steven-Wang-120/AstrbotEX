"""Trusted JetMax control v2. The physical ledger remains authoritative."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import sqlite3
import threading
import time
import uuid

from .core.actions.models import TERMINAL_STATUSES
from .jetmax_language.models import ObservationUnavailable
from .jetmax_language.runtime import Runtime
from .jetmax_language.search_archive import SearchArchive
from .jetmax_language.skills import canonical, digest, wire_ref
from .jetmax_language.step import JetMaxStep

FIELDS = {
    "catalog.get": (set(), set()),
    "skill.get": ({"skill_ref","catalog_version"},set()),
    "execution.submit": ({"steps","catalog_version","prompt_version"},set()),
    "execution.get": ({"execution_ref"},{"asset_request","refresh_observation","search_step_ref","feedback_step_ref"}),
    "execution.assess": ({"execution_ref","step_ref","terminal_event_id","verdict","reason","evidence_refs"},set()),
    "execution.cancel": ({"execution_ref","reason"},set()),
    "execution.help_reply": ({"execution_ref","help_ref","reply_text"},set()),
}
COMMON = {"schema_version","request_id","caller_ref","ex_session"}


class ExecutionAdapter:
    def __init__(self, root, trusted_context, runtime):
        root.mkdir(parents=True, exist_ok=True)
        self.path = root / "real_steps.sqlite3"
        self.scope_for = trusted_context
        self.runtime = runtime
        self.archive = SearchArchive(root)
        self.lock = threading.RLock()
        self.workers = ThreadPoolExecutor(max_workers=2, thread_name_prefix="jetmax-step")
        self.active = {}
        self.fixed_wrist_handoffs = {}
        self.closed = False
        with closing(self.db()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS steps(
                id TEXT PRIMARY KEY, scope TEXT, rid TEXT, hash TEXT, session TEXT, state TEXT,
                data TEXT, UNIQUE(scope,rid))""")
            db.execute("UPDATE steps SET state='recovery_review' WHERE state IN ('binding','admitting','verifying')")

        self.shutdown = threading.Event()
        self.monitor = threading.Thread(target=self.observe_terminals, name="jetmax-ledger-monitor", daemon=True)
        self.monitor.start()

    def observe_terminals(self):
        while not self.shutdown.wait(.1):
            with self.lock:
                pending = [key for key, value in self.active.items() if value is not None]
            for execution in pending:
                try:
                    facts = self.runtime.facts(execution)
                    with self.lock, closing(self.db()) as db:
                        if self.closed or execution not in self.active:
                            continue
                        row = db.execute("SELECT * FROM steps WHERE id=?", (execution,)).fetchone()
                        if row["state"] != "submitted":
                            continue
                        if len(facts) == 1 and facts[0]["status"] in TERMINAL_STATUSES:
                            self.terminal(execution, row, facts[0], True)
                        elif not facts:
                            failure = getattr(self.runtime, "dispatch_failure", lambda _: None)(execution)
                            if failure:
                                self.active.pop(execution, None)
                                self.update(execution, "rejected", reason=failure)
                except (OSError, RuntimeError, TimeoutError, sqlite3.Error):
                    continue  # Shutdown or transient ledger I/O. A read never resends.

    def terminal(self, execution, row, physical, same_session):
        info = json.loads(row["data"])
        if row["state"] in {"assessed","verifying","waiting_assessment","cancel_requested"}:
            return row["state"]
        local = self.active.pop(execution, None)
        fields = dict(terminal_event_id=physical["event_id"])
        if physical["status"] == "succeeded":
            fields.update(completed_prefix=[info["current_step_ref"]], unexecuted_suffix=[])
        if info["group"] == "C":
            state = "waiting_assessment"
        elif local and physical.get("recorded_ns") is not None and same_session and not self.closed:
            self.update(execution, "verifying", **fields)
            self.workers.submit(self.verify, execution, *local, physical)
            return "verifying"
        else:
            state = "assessed"
            fields["assessment"] = dict(verdict="unknown", reason="terminal_evidence_unavailable",
                                        terminal_event_id=physical["event_id"])
        self.update(execution, state, **fields)
        return state

    def db(self):
        db = sqlite3.connect(self.path, timeout=2)
        db.row_factory = sqlite3.Row
        return db

    def close(self):
        with self.lock:
            self.closed = True
        self.shutdown.set()
        self.monitor.join()
        self.workers.shutdown(wait=True, cancel_futures=True)

    def handle(self, connection, method, payload, binary):
        rid = payload.get("request_id") if isinstance(payload, dict) else None
        reply = dict(schema_version=2, request_id=rid, ok=False, data=None, error=None)
        try:
            name = method.removeprefix("jetmax.")
            if method != "jetmax." + name or name not in FIELDS:
                raise ValueError("unsupported_method")
            required, optional = FIELDS[name]
            if (binary is not None or not isinstance(payload, dict) or len(canonical(payload)) > 131072
                    or not (COMMON | required) <= payload.keys() or payload.keys() - COMMON - required - optional
                    or type(payload["schema_version"]) is not int or payload["schema_version"] != 2):
                raise ValueError("invalid_fields_or_contract_version")
            for key in payload:
                if key.endswith("_ref") or key in COMMON - {"schema_version"} or key in ("terminal_event_id","catalog_version","prompt_version"):
                    if not wire_ref(payload[key]):
                        raise ValueError("invalid_identity")
            bound = self.scope_for(connection)
            if not bound or not bound.ready or len(bound.route_refs) != 1 or bound.ex_session != payload["ex_session"]:
                raise ValueError("binding_mismatch")
            route, = bound.route_refs
            identity = dict(robot_id=bound.robot_id, route_ref=route, ex_session=bound.ex_session)
            scope = self.archive.scope(connection, bound.robot_id, route, payload["caller_ref"])
            if name == "catalog.get":
                data = self.runtime.project(self.runtime.catalog(), identity)
            elif name == "skill.get":
                data = self.runtime.catalog().skill_get(payload["skill_ref"], payload["catalog_version"])
            elif name == "execution.submit":
                data = self.submit(identity, scope, payload)
            else:
                data = self.operation(name, identity, scope, payload)
            if len(canonical(data)) > 128*1024-512:
                raise ValueError("response_too_large")
            reply.update(ok=True, data=data)
        except (ValueError, KeyError, TypeError, OSError, RuntimeError, LookupError, sqlite3.Error) as exc:
            code = str(exc)[:256] if isinstance(exc, (ValueError, ObservationUnavailable)) else type(exc).__name__
            reply["error"] = dict(code=code, message=code, fields=[])
        return reply, None

    def submit(self, identity, scope, p):
        steps = p["steps"]
        if not isinstance(steps, list) or len(steps) != 1:
            raise ValueError("single_step_required")
        if (not isinstance(steps[0], dict) or set(steps[0]) != {"text"} or not isinstance(steps[0]["text"], str)
                or not steps[0]["text"].strip() or len(steps[0]["text"]) > 2048):
            raise ValueError("invalid_steps")
        fingerprint = digest(canonical([steps,p["catalog_version"],p["prompt_version"]]))
        with self.lock, closing(self.db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM steps WHERE scope=? AND rid=?", (canonical(scope),p["request_id"])).fetchone()
            if row:
                if row["hash"] != fingerprint:
                    raise ValueError("request_content_conflict")
                return dict(execution_ref=row["id"], state=row["state"], group=json.loads(row["data"])["group"],
                            idempotent_replay=True)
            cat = self.runtime.catalog()
            if (p["catalog_version"],p["prompt_version"]) != (cat.catalog_version,cat.prompt_version):
                raise ValueError("version_mismatch")
            projection = self.runtime.project(cat, identity)
            execution = "ex-" + uuid.uuid4().hex
            step = "step-" + uuid.uuid4().hex
            state = "binding" if projection["execution_gate"] else "blocked"
            if state == "binding" and (self.closed or len(self.active) >= 32):
                raise ValueError("step_capacity_unavailable")
            info = dict(group=projection["group"], current_step_ref=step, frozen_versions=cat.versions,
                        assessment=None, reason=None if state == "binding" else "gate_or_profile_blocked",
                        blocked_actions={a["action_id"]:a["readiness"].get("blocked_reasons",[])
                                         for a in projection.get("actions",[]) if not a["readiness"]["permitted"]},
                        missing_fields=[], completed_prefix=[], unexecuted_suffix=steps)
            db.execute("INSERT INTO steps VALUES(?,?,?,?,?,?,?)",(execution,canonical(scope),p["request_id"],
                       fingerprint,identity["ex_session"],state,canonical(info)))
            db.commit()
            if state == "binding":
                self.active[execution] = None
                self.workers.submit(self.bind, execution, cat, identity, steps[0]["text"], step, projection["group"])
        return dict(execution_ref=execution, group=info["group"], state=state, idempotent_replay=False)

    def update(self, execution, state, **fields):
        with self.lock, closing(self.db()) as db, db:
            row = db.execute("SELECT data FROM steps WHERE id=?", (execution,)).fetchone()
            info = json.loads(row[0])
            info.update(fields)
            db.execute("UPDATE steps SET state=?,data=? WHERE id=?", (state, canonical(info), execution))

    def bind(self, execution, catalog, identity, text, step, group):
        try:
            backend = self.runtime.decision.backend
            if not hasattr(backend,"epoch"):
                raise ValueError("model_backend_unavailable")
            work = JetMaxStep.capture(catalog, backend, self.runtime.observations, group, text=text)
            if ("fixed_wrist" in (catalog.profile or {}) and (text.strip() in ("接近基座相机的方块", "抓取基座相机的方块") or text.strip().startswith("放回 "))
                    and getattr(backend, "structured_only", False)):
                from astrbot_ex.fixed_wrist.binding import decorate
                decorate(work.reading, self.runtime.decision.observations, publish=True,
                         max_age_ms=self.runtime.fixed_wrist_source.max_age_ms)
            result = work.bind(text)
            with self.lock:
                if self.closed or execution not in self.active:
                    return
                if result["state"] != "bound":
                    self.update(execution,result["state"], binding=result,reason=result["reason"],
                                help_ref=("help-"+uuid.uuid4().hex) if result["state"]=="need_intent" else None)
                    self.active.pop(execution,None)
                    return
                action = result["action_id"]
                def guard():
                    if self.closed or execution not in self.active or self.runtime.decision.backend is not backend or work.epoch != backend.epoch:
                        raise ValueError("backend_changed")
                    live_catalog = self.runtime.catalog()
                    if live_catalog is not catalog and live_catalog.versions != catalog.versions:
                        raise ValueError("owner_contract_changed")
                    projection = self.runtime.project(catalog, identity, action_id=action)
                    row = next(r for r in projection["actions"] if r["action_id"] == action)
                    if not row["readiness"]["permitted"]:
                        raise ValueError("execution_not_authorized")
                    work.binder_recheck(result)
                self.active[execution] = (work,result)
                self.update(execution,"admitting",binding=result)
                self.runtime.start(execution,step,identity["ex_session"],text,result,guard)
                self.update(execution,"submitted")
        except Exception as exc:
            with self.lock:
                if execution in self.active:
                    self.update(execution,"wait_observation" if isinstance(exc,ObservationUnavailable) else "recovery_review",
                                reason=str(exc)[:240])
                    self.active.pop(execution,None)

    def operation(self, name, identity, scope, p):
        execution = p["execution_ref"]
        with self.lock, closing(self.db()) as db:
            row = db.execute("SELECT * FROM steps WHERE id=? AND scope=?", (execution,canonical(scope))).fetchone()
            if not row:
                raise ValueError("execution_unavailable")
            same_session = row["session"] == identity["ex_session"]
            if name != "execution.get" and not same_session:
                raise ValueError("execution_session_changed")
            info = json.loads(row["data"])
            step = info["current_step_ref"]
            if name == "execution.get":
                options = set(p) - COMMON - {"execution_ref"}
                if len(options)>1 or type(p.get("refresh_observation",False)) is not bool:
                    raise ValueError("invalid_execution_query")
                if "feedback_step_ref" in p:
                    if not same_session:
                        raise ValueError("execution_session_changed")
                    self.archive.release_images(scope,execution,p["feedback_step_ref"])
                    return dict(execution_ref=execution,feedback_recorded=True)
                if "asset_request" in p:
                    return self.archive.chunk(scope,execution,p["asset_request"])
            facts = self.runtime.facts(execution)
            if len(facts)>1:
                raise ValueError("multiple_physical_commands_for_step")
            physical = facts[0] if facts else {}
            event = physical.get("event_id") if physical.get("status") in TERMINAL_STATUSES else None
            state = row["state"]
            if name == "execution.cancel":
                if not isinstance(p["reason"],str) or not 0<len(p["reason"])<=2048:
                    raise ValueError("invalid_cancel_reason")
                self.active.pop(execution,None)
                self.update(execution,"cancel_requested",cancel_reason=p["reason"])
                self.runtime.cancel(execution,identity["ex_session"],p["reason"])
                return dict(execution_ref=execution,cancel_requested=True,driver_receipt=physical.get("status"),
                            stop_evidence=physical.get("stop_evidence"),
                            held_resources=physical.get("held_resources",[]))
            if name == "execution.assess":
                if (info["group"]!="C" or not event or event!=p["terminal_event_id"] or p["step_ref"]!=step
                        or p["verdict"] not in ("success","failure","unknown") or not isinstance(p["reason"],str)
                        or not 0<len(p["reason"])<=2048 or not isinstance(p["evidence_refs"],list)
                        or len(p["evidence_refs"])>32 or not all(wire_ref(v) for v in p["evidence_refs"])):
                    raise ValueError("assessment_mismatch")
                allowed = {event, physical["command_id"]}
                for ref in physical.get("details",{}).get("evidence_refs",[]):
                    if wire_ref(ref):
                        allowed.add(ref)
                if set(p["evidence_refs"])-allowed:
                    raise ValueError("foreign_evidence")
                assessment = {k:p[k] for k in ("terminal_event_id","verdict","reason","evidence_refs")}
                assessment["policy_versions"] = info["frozen_versions"]["policies"]
                if info["assessment"] and info["assessment"]!=assessment:
                    raise ValueError("assessment_conflict")
                self.update(execution,"assessed",assessment=assessment)
                return dict(execution_ref=execution,assessment=assessment,physical=physical)
            if name == "execution.help_reply":
                if (p["help_ref"]!=info.get("help_ref") or not isinstance(p["reply_text"],str)
                        or not 0<len(p["reply_text"])<=2048 or state not in ("need_intent","help_replied")):
                    raise ValueError("help_mismatch")
                if state=="help_replied" and info.get("help_reply")!=p["reply_text"]:
                    raise ValueError("help_reply_conflict")
                self.update(execution,"help_replied",help_reply=p["reply_text"])
                return dict(execution_ref=execution,accepted=True,new_submit_required=True)
            if event:
                state = self.terminal(execution, row, physical, same_session)
                info = json.loads(db.execute("SELECT data FROM steps WHERE id=?", (execution,)).fetchone()[0])
            result = dict(info, execution_ref=execution,state=state,terminal_event_id=event,physical=physical,
                          command_refs=[f["command_id"] for f in facts],goal_refs=["goal-"+execution] if facts else [],
                          resource_state=physical.get("held_resources",[]),observation=None)
            if p.get("refresh_observation"):
                raw = self.runtime.read_worldstate()
                result["observation"] = raw["snapshot"] if raw else None
            self.add_search(result,scope,execution,p.get("search_step_ref"))
            return result

    def add_search(self, result, scope, execution, step):
        with closing(self.archive._connect()) as db:
            exists = db.execute("SELECT 1 FROM scans WHERE execution=?", (execution,)).fetchone()
        if exists:
            search = self.archive.projection(scope,execution,step)
            for key in ("search_step_refs","search_result","search_outcome"):
                result[key] = search[key]
        elif step is not None:
            raise ValueError("search_step_unavailable")

    def owner_context(self, owner, command):
        execution = command["goal_id"].removeprefix("goal-")
        with self.lock, closing(self.db()) as db:
            local = self.active.get(execution)
            row = db.execute("SELECT * FROM steps WHERE id=?", (execution,)).fetchone()
            if (not row or not local or row["state"] not in ("admitting","submitted")
                    or row["session"] != command["ex_session"] or command["owner"] != owner):
                raise ValueError("parent_execution_unavailable")
            work,binding = local
            if binding["action_id"] != command["action_id"] or binding["params"] != command["params"]:
                raise ValueError("parent_binding_mismatch")
            info = json.loads(row["data"])
            def record_stop(stamp):
                with self.lock:
                    if execution in self.active:
                        self.update(execution,"submitted",chassis_stopped_ns=stamp)
            def check_handoff():
                # A new process cannot compare a previous boot's monotonic readings.
                with closing(self.db()) as db:
                    driven = db.execute("SELECT id, session, data FROM steps WHERE json_extract(data,'$.binding.action_id') "
                                        "LIKE 'jetmax_navigation.%' AND json_extract(scope,'$[1]')=? "
                                        "ORDER BY rowid DESC LIMIT 1", (json.loads(row["scope"])[1],)).fetchone()
                if driven:
                    previous = json.loads(driven["data"])
                    stamp = previous.get("chassis_stopped_ns")
                    if driven["session"] != row["session"] or type(stamp) is not int:
                        raise ValueError("chassis_stop_unconfirmed")
                    sample=self.runtime.observations.read()
                    camera = (work.catalog.profile or {}).get("workspace_camera_id","camera1")
                    if camera not in ("camera1","camera2") or camera not in sample.assets:
                        raise ObservationUnavailable("workspace_camera_unavailable")
                    camera_port = "camera" if camera == "camera1" else "camera2"
                    for port in (camera_port,"joint_base","joint_shoulder","joint_elbow","joint_gripper"):
                        self.runtime.observations.check_source(sample,port,stamp)
            observations = self.runtime.observations
            vision = getattr(self, "annotated_vision", None)
            if owner == "jetmax_basic_actions" and "fixed_wrist" in (work.catalog.profile or {}):
                from astrbot_ex.fixed_wrist.control import FixedWrist
                from .fixed_wrist.segment import SegmentObservations
                from .core.actions.ledger import OwnerBinding
                dispatcher = self.runtime.server.action_service.dispatcher
                owner_binding = OwnerBinding(owner, command["plugin_generation"])
                def pin(port, stamp):
                    dispatcher.record_segment_frame(command["command_id"], owner_binding, port, stamp,
                                                    max_age_ms=observations.max_age_ms)
                observations = SegmentObservations(observations, work.reading, pin, work.catalog.profile["fixed_wrist"])
                vision = FixedWrist(work.catalog.profile, work.reading, self.fixed_wrist_handoffs)
            return dict(catalog=work.catalog,observations=observations,scope=json.loads(row["scope"]),
                        step=info["current_step_ref"],execution=execution,group=info["group"],archive=self.archive,
                        record_stop=record_stop,check_handoff=check_handoff,vision=vision)

    def verify(self, execution, work, binding, physical):
        try:
            owner = binding["action_id"].split(".",1)[0]
            slot = self.runtime.registry.get(owner)
            required = physical["details"].get("verification_sources",[])
            def evaluate(bound, reading):
                if not slot or not slot.has_method("evaluate_step"):
                    return None
                return slot.call("evaluate_step",bound,reading,dict(physical,verification_profile=work.catalog.profile))
            deadline = time.monotonic() + min(1, getattr(getattr(work.backend,"config",None),"deadline_ms",1000)/1000)
            posterior = None
            while required and time.monotonic() < deadline:
                try:
                    posterior = work.observations.after(work.reading, physical["event_id"], physical["recorded_ns"], required)
                    break
                except ObservationUnavailable:
                    if self.shutdown.wait(.04):
                        break
            verdict = work.verify_step(binding,physical["event_id"],physical["recorded_ns"],required,evaluate,posterior=posterior)
        except Exception as exc:
            verdict = dict(verdict="unknown",reason=str(exc)[:240])
        with self.lock, closing(self.db()) as db:
            state = db.execute("SELECT state FROM steps WHERE id=?", (execution,)).fetchone()
            if state and state[0] == "verifying":
                self.update(execution,"assessed",assessment=dict(verdict,terminal_event_id=physical["event_id"]))


def install(server, data_root):
    runtime = Runtime(server,data_root)
    adapter = ExecutionAdapter(data_root/"execution",server.connections.control_trusted_context,runtime)
    server.local_plugins.jetmax_owner_context = adapter.owner_context
    server.connections.set_jetmax_handler(adapter.handle)
    return adapter
