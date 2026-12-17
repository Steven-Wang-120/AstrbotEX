"""Dashboard overrides and a shared, schema-checked text-to-action binder."""
from __future__ import annotations

import copy
import hashlib
import json
import threading
from collections import Counter
from pathlib import Path

from astrbot_ex.core.actions.models import measure_json_budget, validate_params

from .backends.openai_json import MAX_ACTIONS, BindingError
from .config import ManagementError, atomic_json, storage_recovery_pending


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def _prompt(value):
    if not isinstance(value, str) or len(value) > 4000:
        raise ManagementError("invalid_action_prompt", 400)
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise ManagementError("invalid_action_prompt", 400) from None
    return value.strip()


class ExpiredBindingFeedback(BindingError):
    """A bound provider can raise this only for an expired ObservationStore row.

    Source-specific checks remain the provider's responsibility on every pass.
    Store only envelope metadata, never the payload or a replacement command.
    """

    def __init__(self, code, row):
        super().__init__(code)
        if row["health"] != {"status": "stale", "reason_code": "observation_expired"}:
            raise ValueError("feedback_not_expired")
        self.source = row["source_id"]
        self.epoch = row["source_epoch"]
        self.description = row["description_hash"]
        self.seq = row["seq"]
        self.received = row["received_monotonic_ns"]
        self.age_ms = row["age_ms"]
        self.details = {"source_id": self.source, "seq": self.seq, "age_ms": self.age_ms}

    def newer(self, observations):
        rows = observations.snapshot([self.source])
        if not rows:
            raise RuntimeError("observation_missing")
        row = rows[0]
        if row["source_epoch"] != self.epoch:
            raise RuntimeError("observation_source_epoch_changed")
        if row["description_hash"] != self.description:
            raise RuntimeError("observation_description_changed")
        if row["seq"] == self.seq and row["received_monotonic_ns"] == self.received:
            if row["health"]["status"] != "stale":
                raise RuntimeError("observation_not_newer")
            return False
        if row["seq"] <= self.seq or row["received_monotonic_ns"] <= self.received:
            raise RuntimeError("observation_not_newer")
        if row["health"]["status"] != "ok":
            raise RuntimeError(row["health"]["reason_code"])
        return True


class ActionPrompts:
    def __init__(self, catalog, data_root):
        self.catalog = catalog
        self.legacy = None
        self.path = Path(data_root) / "profiles" / "default" / "action_prompts.json"
        self._lock = threading.RLock()
        self.reload()

    def reload(self):
        with self._lock:
            self._error = None
            self._revision, self._overrides = 0, {}
            try:
                if storage_recovery_pending(self.path) or self.path.is_symlink():
                    raise ValueError()
                if not self.path.exists():
                    return
                if self.path.stat().st_size > 4 * 1024 * 1024:
                    raise ValueError()
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if (set(raw) != {"schema_version", "revision", "overrides"}
                        or raw["schema_version"] != 1 or type(raw["revision"]) is not int or raw["revision"] < 0
                        or not isinstance(raw["overrides"], dict) or len(raw["overrides"]) > 256):
                    raise ValueError()
                for action_id, override in raw["overrides"].items():
                    if (not isinstance(action_id, str) or not isinstance(override, dict)
                            or set(override) != {"action_version", "prompt"}
                            or not isinstance(override["action_version"], str)
                            or not _prompt(override["prompt"])):
                        raise ValueError()
                self._revision, self._overrides = raw["revision"], raw["overrides"]
            except (AttributeError, KeyError, OSError, TypeError, ValueError, RecursionError, ManagementError):
                self._error = "action_prompt_storage_unavailable"

    def _registered_rows(self):
        snapshot = self.catalog.snapshot()
        rows = []
        for entry in snapshot.entries:
            for action in entry["manifest"]["actions"]:
                can_start = "start" in action["operations"]
                rows.append({
                    **action, "owner": entry["owner"], "dispatch_only": False,
                    "available": entry["available"] and can_start,
                    "unavailable_reason": entry["unavailable_reason"] or ("" if can_start else "start_unsupported"),
                })
        if self.legacy is not None:
            topic_actions = self.legacy.text_topic_actions()
            counts = Counter(row["action_id"] for row in [*rows, *topic_actions])
            for row in topic_actions:
                if counts[row["action_id"]] > 1:
                    row = {**row, "available": False, "unavailable_reason": "duplicate_action_id"}
                rows.append({**row, "dispatch_only": True})
        return snapshot.revision, rows

    def registered_actions(self):
        """Read-only A.E.B directory. No EX prompt text or execution authority."""
        _, rows = self._registered_rows()
        by_id = {}
        for row in rows:  # A V2 declaration takes precedence over a colliding legacy ID.
            action_id = row["action_id"]
            by_id.setdefault(action_id, {"action_id": action_id, "available": bool(row["available"])})
        return [by_id[action_id] for action_id in sorted(by_id)]

    def snapshot(self):
        with self._lock:
            if self._error:
                raise ManagementError(self._error, 503)
            revision, registered = self._registered_rows()
            rows = [self._action_row(action) for action in registered]
            return {"prompt_revision": self._revision, "catalog_revision": revision,
                    "actions": sorted(rows, key=lambda row: (row["owner"], row["action_id"]))}

    def _action_row(self, action):
        default = action.get("prompt", "")
        version = _digest([action["owner"], action["description"], action["schema"], default,
                           action.get("command_topic"), action.get("requires_blocks")])
        key = f'{1 if action["dispatch_only"] else 2}:{action["owner"]}:{action["action_id"]}'
        override = self._overrides.get(key)
        source = ("override" if override and override["action_version"] == version else
                  "stale" if override else "default")
        return {**action, "action_key": key, "action_version": version, "prompt_source": source,
                "default_prompt": default, "override_prompt": override["prompt"] if override else None,
                "prompt": override["prompt"] if source == "override" else default}

    def save(self, action_key, prompt, *, prompt_revision, action_version):
        with self._lock:
            snapshot = self.snapshot()
            if type(prompt_revision) is not int or prompt_revision != self._revision:
                raise ManagementError("action_prompt_revision_conflict")
            row = next((item for item in snapshot["actions"] if item["action_key"] == action_key), None)
            if row is None:
                raise ManagementError("action_not_found", 404)
            if row["action_version"] != action_version:
                raise ManagementError("action_manifest_changed")
            updated = copy.deepcopy(self._overrides)
            value = _prompt(prompt) if prompt is not None else ""
            if value:
                updated[action_key] = {"action_version": action_version, "prompt": value}
            else:
                updated.pop(action_key, None)
            if len(updated) > 256:
                raise ManagementError("too_many_action_prompts", 400)
            if updated != self._overrides:
                try:
                    atomic_json(self.path, {"schema_version": 1, "revision": self._revision + 1, "overrides": updated})
                except (OSError, ManagementError):
                    if storage_recovery_pending(self.path):
                        self._error = "action_prompt_storage_unavailable"
                    raise ManagementError("action_prompt_save_failed", 503) from None
                self._revision += 1
                self._overrides = updated
            return self.snapshot()

    @property
    def catalog_ready(self):
        try:
            return any(action["available"] for action in self.snapshot()["actions"])
        except ManagementError:
            return False

    def bind_text(self, backend, instruction, *, draft=None, has_following=False):
        return self._bind_actions(backend, instruction, draft=draft, has_following=has_following)

    def bind_task(self, payload):
        actions = payload["allowed_actions"]
        if len(actions) != 1 or set(payload["parameters"]) != set(actions):
            raise BindingError("single_bound_action_required")
        aid = actions[0]
        choice = {"action_id": aid, "params": payload["parameters"][aid]}
        result = self._bind_actions(None, payload["goal_text_en"], selected=[choice])
        bound = result.get("actions", [])
        if len(bound) != 1 or bound[0]["dispatch_only"]:
            raise BindingError("controlled_action_required")
        return bound[0]

    def _bind_actions(self, backend, instruction, *, draft=None, has_following=False, selected=None):
        if not isinstance(instruction, str) or not instruction.strip() or len(instruction) > 4000:
            raise ManagementError("invalid_action_instruction", 400)
        snapshot = self.snapshot()
        eligible = {row["action_id"]: row for row in snapshot["actions"] if row["available"]}
        if draft is not None:
            row = next((row for row in eligible.values() if row["action_key"] == draft["action_key"]), None)
            if row is None:
                raise ManagementError("action_unavailable")
            if row["action_version"] != draft["action_version"]:
                raise ManagementError("action_manifest_changed")
            row["prompt"] = _prompt(draft["prompt"]) or row["default_prompt"]
        if not eligible:
            return {"state": "needs_input", "reason": "no_available_actions"}
        choices = [{key: row[key] for key in ("action_id", "description", "schema", "prompt", "dispatch_only")}
                   for row in eligible.values()]
        output = backend.bind_actions(instruction, choices) if selected is None else selected
        if not isinstance(output, list) or len(output) > MAX_ACTIONS or measure_json_budget(output) is not None:
            raise BindingError("invalid_model_action")
        if not output:
            return {"state": "needs_input", "reason": "missing_or_ambiguous_instruction"}
        actions = []
        for index, item in enumerate(output):
            if (not isinstance(item, dict) or set(item) != {"action_id", "params"}
                    or not isinstance(item["action_id"], str) or not isinstance(item["params"], dict)):
                raise BindingError("invalid_model_action")
            row = eligible.get(item["action_id"])
            if row is None:
                raise BindingError("model_action_not_available")
            if validate_params(row["schema"], item["params"]):
                raise BindingError("model_parameter_schema_invalid")
            if row["dispatch_only"] and (has_following or index + 1 != len(output)):
                return {"state": "needs_input", "reason": "legacy_action_requires_final_position"}
            actions.append({"state": "ready", "action_id": row["action_id"], "params": item["params"],
                            "owner": row["owner"], "catalog_revision": snapshot["catalog_revision"],
                            "dispatch_only": row["dispatch_only"], "action_key": row["action_key"],
                            "action_version": row["action_version"]})
        self.validate_binding(actions[-1])
        return {"state": "ready", "actions": actions, "model": backend.config.model if backend is not None else "task_planner"}

    def validate_binding(self, binding):
        if self.catalog.snapshot_if_changed(binding["catalog_revision"]) is not None:
            raise BindingError("action_catalog_changed")
        if binding["dispatch_only"]:
            row = next((row for row in self.snapshot()["actions"] if row["action_key"] == binding["action_key"]), None)
            if row is None or not row["available"] or row["action_version"] != binding["action_version"]:
                raise BindingError("action_catalog_changed")

    def execution_params(self, binding):
        self.validate_binding(binding)
        return binding["params"]

    def prepare_terminal_topic(self, binding):
        self.validate_binding(binding)
        return self.legacy.prepare_terminal_topic(binding)
