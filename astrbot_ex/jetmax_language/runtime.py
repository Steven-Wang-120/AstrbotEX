"""JetMax uses the same actor, goal, dispatcher and ledger authorities as other EX owners."""
import json
import os
import threading
from pathlib import Path

from astrbot_ex.core.actions.ledger import OwnerBinding
from astrbot_ex.core.actions.models import TERMINAL_STATUSES
from .live import LiveObservations
from .registry import DEFAULT_ROOT, Registry
from .skills import read_json


class BoundStep:
    text_input = True

    def __init__(self, service, goal_id, owner, binding, guard):
        self.goals = service.goals
        self.goal_id, self.bound_owner = goal_id, owner
        self.provider, self.binding, self.guard = self, binding, guard
        self.steps = [{}]
        self.phase = "running"

    @property
    def active(self):
        return self.phase == "running"

    def owns(self, goal):
        return goal is not None and goal.payload()["goal_id"] == self.goal_id

    def validate_binding(self, binding):
        self.guard()

    def complete(self, goal, epoch, summary):
        if self.owns(goal) and self.goals.finish_stopped(goal, epoch):
            self.phase = summary["status"]
            return True
        return False

    def cancel(self, reason):
        self.phase = "canceled"


class Runtime:
    def __init__(self, server, data_root):
        self.server = server
        self.data_root = Path(data_root)
        self.decision = server.decision_service
        self.registry = server.controller.runtime.registry
        self.ledger = server.action_ledger
        self._catalog_lock = threading.Lock()
        self._cached_catalog = None
        self.observations = LiveObservations(self.read_control_observation)
        config = self.data_root / "profiles/default/jetmax_real.json"
        self.device_profile = read_json(config).get("fixed_wrist") if config.is_file() else None
        if isinstance(self.device_profile, dict):
            self.observations.fixed_wrist_age_ms = self.device_profile.get("max_frame_age_ms", 200)
            self.observations.decision_frames = self.decision.observations

    def read_control_observation(self):
        """Read the owner's local cache. Never wait for a dashboard subscriber."""
        slot = self.registry.get("jetmax_joint")
        if not slot or not slot.runtime_started or not slot.has_method("capture_control_observation"):
            return None
        reading = slot.plugin.capture_control_observation()
        if not reading:
            return None
        basic = self.registry.get("jetmax_basic_actions")
        if (self.device_profile and basic and basic.runtime_started
                and basic.has_method("attach_camera_observations")):
            reading = basic.plugin.attach_camera_observations(reading, self.data_root, self.device_profile)
        return reading

    def catalog(self):
        default = DEFAULT_ROOT / "real_profile.json"
        path = self.data_root / "profiles/default/jetmax_real.json"
        profile_path = path if path.is_file() else default
        declared = []
        for reference in sorted((DEFAULT_ROOT / "manifests").glob("*.json")):
            record = self.server.local_plugins.records.get(reference.stem)
            actual = record.root / "plugin.json" if record else self.data_root / "plugins/control" / reference.stem / "plugin.json"
            declared.append(actual if record or actual.is_file() else reference)
        # Watch directory entries as well as each loaded file. A replacement,
        # in-place edit, deletion or plugin/profile switch invalidates the cache.
        roots = (profile_path, *declared)
        def signature(paths):
            result = []
            for dependency in paths:
                try:
                    st = os.stat(dependency)
                except FileNotFoundError:
                    result.append(None)
                else:
                    result.append((st.st_dev, st.st_ino, st.st_size, st.st_ctime_ns, st.st_mtime_ns))
            return result

        with self._catalog_lock:
            if self._cached_catalog:
                old_roots, dependencies, previous, cached = self._cached_catalog
                if roots == old_roots and signature(dependencies) == previous:
                    return cached
            dependencies = tuple({DEFAULT_ROOT, *DEFAULT_ROOT.rglob("*"), *roots})
            before = signature(dependencies)
            profile = read_json(profile_path)
            if profile.get("sensor_origin") != "real" or profile.get("group", "C") not in ("A", "C"):
                raise ValueError("invalid_real_profile")
            catalog = Registry.load(manifests=declared).freeze(profile)
            if signature(dependencies) != before:
                raise ValueError("catalog_changed_during_load")
            self._cached_catalog = (roots, dependencies, before, catalog)
            return catalog

    def project(self, catalog, identity, *, action_id=None):
        actions = catalog.actions
        facts = {}
        capabilities = self.server.capability_catalog.snapshot()
        device_errors = {}
        sdk_actions = set()
        for aid, action in actions.items():
            if action_id is not None and aid != action_id:
                continue
            owner = action["owner_plugin"]
            slot = self.registry.get(owner)
            if not slot or not slot.enabled or not slot.has_method("jetmax_port_facts"):
                continue
            if owner == "jetmax_basic_actions" and "fixed_wrist" in catalog.profile:
                device_errors[aid] = (slot.plugin.profile_blockers(catalog.profile)
                                      if slot.has_method("profile_blockers") else ["device_adapter_unavailable"])
            if slot.has_method("jetmax_port_facts_for_entry"):
                facts[aid] = slot.plugin.jetmax_port_facts_for_entry(action)
            else:
                facts[aid] = slot.plugin.jetmax_port_facts(aid)
            if facts[aid].get("scoped_sdk_ready") is True:
                sdk_actions.add(aid)
        health = self.server.segment_store.health
        journal_ready = not (health.blocked or health.faulted or health.closed)
        gate = journal_ready and self.decision.mode == "execute" and self.server.action_service.control_mode == "decision"
        result = catalog.project(identity, catalog.profile.get("group", "C"), execution_gate=gate,
                                 profile_ready=True, runtime=facts, capabilities=capabilities, action_id_filter=action_id)
        locked = getattr(getattr(self.server, "action_dispatcher", None), "locked_resources", frozenset())
        for entry in result["actions"]:
            errors = device_errors.get(entry["action_id"])
            if errors:
                entry["readiness"]["blocked_reasons"].extend(errors)
                entry["readiness"]["permitted"] = False
            denied = locked.intersection(actions[entry["action_id"]]["resources"])
            if denied:
                entry["readiness"]["blocked_reasons"].extend("resource_locked:" + r for r in sorted(denied))
                entry["readiness"]["permitted"] = False
            if not journal_ready:
                entry["readiness"]["blocked_reasons"].append("segment_journal_unavailable")
            if entry["action_id"] not in sdk_actions:
                entry["readiness"]["blocked_reasons"].append("controlled_action_unavailable")
                entry["readiness"]["permitted"] = False
        result["execution_gate"] = any(r["readiness"]["permitted"] for r in result["actions"])
        return result

    def start(self, execution, step, session, text, binding, guard):
        goal_id = "goal-" + execution
        owner = binding["action_id"].split(".", 1)[0]
        pipeline = BoundStep(self.decision, goal_id, owner, binding, guard)
        raw = dict(schema_version=1, request_id=execution, ex_session=session, task_id=execution,
                   step_id=step, goal_id=goal_id, goal_text_en="Execute this validated JetMax step once.",
                   allowed_actions=[binding["action_id"]], parameters={binding["action_id"]:binding["params"]},
                   completion={"required_success_actions":[binding["action_id"]]}, lease_ms=60000)
        return self.decision.start_jetmax_step(pipeline, raw)

    def dispatch_failure(self, execution):
        step = self.decision._jetmax_step
        if step and step.goal_id == "goal-" + execution and step.phase in {"rejected","failed","canceled","timed_out"}:
            return getattr(step, "reason", step.phase)
        return None

    def facts(self, execution):
        return self.ledger.step_facts(execution, "goal-" + execution).result(timeout=2)

    def cancel(self, execution, session, reason):
        goal, _, _ = self.decision.goals.current()
        goal = self.decision.goals.pending_replace or goal
        if goal is not None and goal.payload()["goal_id"] == "goal-" + execution:
            self.decision.cancel_goal(dict(schema_version=1, request_id="cancel-" + execution,
                ex_session=session, goal_id=goal.payload()["goal_id"], goal_revision=goal.revision,
                reason_code="user_cancel"))
        # Recovered physical commands may outlive the in-memory goal.
        for fact in self.facts(execution):
            if fact["held_resources"] and fact["status"] not in TERMINAL_STATUSES:
                row = self.ledger.get(fact["command_id"]).result(timeout=2)
                self.server.action_service.cancel(row.command_id, OwnerBinding(row.owner, row.generation), reason)
