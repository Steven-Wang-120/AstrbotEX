from __future__ import annotations

import importlib.util
import copy
import hashlib
import json
import ntpath
import math
import shutil
import sys
import time
import threading
from functools import wraps
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any

from astrbot_ex.core.actions.authorization import ParentAuthorizationService
from astrbot_ex.core.actions.models import (
    ACTION_OWNER_CAPABILITY, ACTION_OWNER_CATEGORY, ACTION_OWNER_RUNTIME_KIND,
    ActionManifestV2, parse_action_manifest,
)
from astrbot_ex.core.actions.plugin_api import PluginActionAPI
from astrbot_ex.core.actions.ledger import OwnerBinding
from astrbot_ex.core.decision.catalog import CapabilityCatalog, CapabilityInput
from astrbot_ex.core.environments.command_contract import CommandContractSeams
from astrbot_ex.core.environments.plugin_api import PluginRosFacade
from astrbot_ex.core.environments.contracts import parse_ports, normalize_bindings
from astrbot_ex.core.environments.models import EnvironmentRevisionConflict
from astrbot_ex.core.event_bus import EventBus
from astrbot_ex.core.plugin_registry import PluginRegistry
from astrbot_ex.core.topic_bus import PluginTopicBus, TopicBus, TopicInbox


ALLOWED_PLUGIN_TYPES = {
    ACTION_OWNER_CAPABILITY,
    "motion_bridge",
    "vision_provider",
    "scan_provider",
    "transport",
    "protocol_codec",
    "telemetry_provider",
    "rule_plugin",
    "policy_plugin",
    "skill_plugin",
    "tool_plugin",
    "trace_plugin",
    "mic_input",
    "speaker_output",
    "interaction_provider",
}

PLUGIN_CATEGORIES = ("vision", "perception", "control", "decision", "special", "interaction")

DEFAULT_CATEGORY_BY_CAPABILITY = {
    ACTION_OWNER_CAPABILITY: ACTION_OWNER_CATEGORY,
    "vision_provider": "vision",
    "scan_provider": "perception",
    "motion_bridge": "control",
    "transport": "control",
    "protocol_codec": "control",
    "telemetry_provider": "perception",
    "rule_plugin": "decision",
    "policy_plugin": "decision",
    "skill_plugin": "decision",
    "tool_plugin": "decision",
    "trace_plugin": "special",
    "mic_input": "interaction",
    "speaker_output": "interaction",
    "interaction_provider": "interaction",
}

RUNTIME_KIND_BY_CAPABILITY = {
    ACTION_OWNER_CAPABILITY: ACTION_OWNER_RUNTIME_KIND,
    "motion_bridge": "motion",
    "scan_provider": "scan",
    "vision_provider": "vision",
    "rule_plugin": "rule",
    "policy_plugin": "policy",
    "skill_plugin": "skill",
    "mic_input": "mic",
    "speaker_output": "speaker",
}


def load_observation_guide(root: Path, relative_path: str) -> dict[str, str]:
    """Read one bounded plain-text guide; status is available/unavailable/rejected."""
    def result(status: str, reason: str = "", text: str = "", content_hash: str = "") -> dict[str, str]:
        return {"status": status, "reason": reason, "text": text, "content_hash": content_hash}

    if not isinstance(relative_path, str) or not relative_path or len(relative_path) > 256:
        return result("unavailable" if relative_path == "" else "rejected", "invalid path")
    if (relative_path.startswith(("/", "\\")) or ntpath.isabs(relative_path)
            or ntpath.splitdrive(relative_path)[0] or "\\" in relative_path
            or ".." in relative_path.replace("\\", "/").split("/")
            or "\x00" in relative_path):
        return result("rejected", "unsafe path")
    try:
        base = root.resolve()
        target = (base / relative_path).resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        return result("rejected", f"cannot resolve guide path: {exc}")
    if target == base or base not in target.parents:
        return result("rejected", "path escapes plugin root")
    try:
        with target.open("rb") as stream:
            raw = stream.read(8193)
    except FileNotFoundError:
        return result("unavailable", "missing guide")
    except (OSError, ValueError) as exc:
        return result("rejected", f"cannot read guide: {exc}")
    if len(raw) > 8192:
        return result("rejected", "guide exceeds 8192 bytes")
    try:
        text = raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return result("rejected", "guide is not UTF-8")
    if (any((ord(char) < 32 and char not in "\n\r\t") or
            127 <= ord(char) <= 159 or ord(char) in (0xFFFE, 0xFFFF)
            for char in text)):
        return result("rejected", "guide contains control or binary characters")
    return result("available", text=text, content_hash=hashlib.sha256(raw).hexdigest())


def _config_locked(method):
    @wraps(method)
    def call(self, *args, **kwargs):
        with self._config_lock:
            return method(self, *args, **kwargs)
    return call


@dataclass(slots=True)
class TopicDeclaration:
    topic: str
    label: str = ""
    schema: str = ""
    fields: tuple[str, ...] = ()


@dataclass(slots=True)
class ActionDeclaration:
    action_id: str
    topic: str
    description: str = ""
    schema: dict[str, Any] = field(default_factory=lambda: {"type": "object", "properties": {}})
    requires_blocks: list[str] = field(default_factory=list)
    requires_runtime_state: list[str] = field(default_factory=list)
    danger: str = "low"
    prompt: str = ""


@dataclass(slots=True)
class PluginManifest:
    id: str
    name: str
    version: str
    entry: str
    provides: list[str]
    description: str = ""
    author: str = ""
    requires: list[str] = field(default_factory=list)
    config_schema: str | None = None
    enabled_default: bool = False
    cover: str | None = None
    dashboard: str | None = None
    voice_dashboard: bool = False
    publishes: list[TopicDeclaration] = field(default_factory=list)
    subscribes: list[TopicDeclaration] = field(default_factory=list)
    actions: list[ActionDeclaration] = field(default_factory=list)
    ros2_ports: list[dict[str, Any]] = field(default_factory=list)
    action_manifest_v2: ActionManifestV2 | None = None
    v2_optional_topics: dict[str, str] = field(default_factory=dict)
    worldstate: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class LocalPluginRecord:
    manifest: PluginManifest
    root: Path
    category: str
    enabled: bool
    loaded: bool = False
    status: str = "installed"
    error: str | None = None
    module_name: str | None = None
    plugin: Any = None
    config_schema: dict[str, Any] | None = None
    ros: PluginRosFacade | None = None
    action_binding: OwnerBinding | None = None
    loaded_config: dict[str, Any] | None = None
    loaded_manifest_hash: str | None = None
    loaded_config_hash: str | None = None
    binding_cleanup_error: str | None = None


class PluginContext:
    def __init__(
        self,
        *,
        plugin_id: str,
        plugin_root: Path,
        config: dict[str, Any],
        event_bus: EventBus,
        topic_bus: TopicBus,
        ros: PluginRosFacade | None = None,
    ) -> None:
        self.plugin_id = plugin_id
        self.plugin_root = plugin_root
        self.config = config
        self.event_bus = event_bus
        self.ros = ros or PluginRosFacade(plugin_id=plugin_id, topic_bus=topic_bus)
        self.topic_bus = PluginTopicBus(topic_bus, plugin_id, self.ros.owner_id)
        self.actions = PluginActionAPI()

    def subscribe(self, topic: str, *, max_messages: int = 1) -> TopicInbox:
        return self.topic_bus.subscribe_inbox(topic, max_messages=max_messages)


class LocalPluginManager:
    def __init__(
        self,
        *,
        plugins_root: Path,
        state_path: Path,
        registry: PluginRegistry,
        event_bus: EventBus,
        topic_bus: TopicBus,
        environment_manager: Any = None,
        action_dispatcher: Any = None,
        capability_catalog: CapabilityCatalog | None = None,
        on_primitive_owner=None,
    ) -> None:
        self.plugins_root = plugins_root
        self.state_path = state_path
        self.registry = registry
        self.event_bus = event_bus
        self.topic_bus = topic_bus
        self.environment_manager = environment_manager
        self.action_dispatcher = action_dispatcher
        self.on_primitive_owner = on_primitive_owner
        self.capability_catalog = capability_catalog
        self._config_lock = threading.RLock()
        self.records: dict[str, LocalPluginRecord] = {}
        # B03 step 2: the contract session is kept in this plain attribute and read
        # without any lock. ``EnvironmentManager.snapshot()`` takes ``environment._lock``
        # and ``EnvironmentManager.select`` calls ``action_service.revoke()`` (which takes
        # ``dispatcher._lock``) *while holding* that lock, so a guard that called
        # ``snapshot()`` would close the cycle ``dispatcher._lock -> environment._lock``
        # against the live ``environment._lock -> dispatcher._lock`` edge. The cache is
        # refreshed from environment events, which are emitted outside the manager's
        # lock, so both readers and the refresh stay lock-free w.r.t. the environment.
        self._session_cache: str | None = None
        self._session_unsubscribe = None
        # B03 step 2: one shared issuer/verifier/send-guard for every real action owner.
        self._authorization = (
            None if action_dispatcher is None else
            ParentAuthorizationService(action_dispatcher,
                                       # The issuer still caps this by the original
                                       # live parent and context deadlines. A fixed
                                       # five-second token must not truncate an
                                       # already-authorized longer motion segment.
                                       ttl_ms=60000,
                                       # One shared read budget, further bounded
                                       # by the original live parent/context lease.
                                       ledger_timeout=60.0,
                                       session_provider=self._contract_session))
        if environment_manager is not None:
            self._refresh_contract_session()
            subscribe = getattr(event_bus, "subscribe", None)
            if callable(subscribe):
                self._session_unsubscribe = subscribe(self._on_environment_event)
        self.plugins_root.mkdir(parents=True, exist_ok=True)
        for category in PLUGIN_CATEGORIES:
            (self.plugins_root / category).mkdir(parents=True, exist_ok=True)

    def _on_environment_event(self, event: Any) -> None:
        """Track session changes from the environment's own emitted events."""
        event_type = getattr(event, "type", "")
        if event_type not in ("environment", "environment_changed", "fault"):
            return
        self._refresh_contract_session()

    def _refresh_contract_session(self) -> None:
        """One read of the environment session; called outside any dispatcher lock.

        The environment emits ``environment_changed`` after every transition, so this
        runs on the manager's event callback rather than on the native send lane.
        """
        manager = self.environment_manager
        if manager is None:
            self._session_cache = None
            return
        try:
            snapshot = manager.snapshot()
        except Exception:
            return
        if not isinstance(snapshot, dict):
            return
        session = snapshot.get("session_id")
        self._session_cache = session if isinstance(session, str) and session else None

    def _contract_session(self) -> str | None:
        """Current B03 contract session, read from memory only (never locks the env)."""
        return self._session_cache

    def _contract_seams(self) -> CommandContractSeams:
        """Bind this facade to the verifier and the configured recovery journal."""
        service = self._authorization
        session = service.session_id() if service is not None else None
        if service is None or session is None:
            return CommandContractSeams()
        return CommandContractSeams(session_id=session, verifier=service,
                                    segment_store=getattr(getattr(self.environment_manager, "recovery", None), "store", None),
                                    send_guard=service)

    @_config_locked
    def discover(self) -> None:
        previous = self.records.copy()
        self.records.clear()
        state = self._load_state()
        for child in sorted(self.plugins_root.iterdir()):
            if not child.is_dir():
                continue
            if child.name in PLUGIN_CATEGORIES:
                for nested in sorted(child.iterdir()):
                    if not nested.is_dir():
                        continue
                    self._discover_plugin_dir(nested, child.name, state)
                continue
            self._discover_plugin_dir(child, None, state)

        # Retain every registered owner, including blocked owners awaiting stop proof.
        for plugin_id, old in previous.items():
            slot = self.registry.get(plugin_id)
            if slot is not None and slot.plugin is old.plugin:
                self.records[plugin_id] = old
            elif old.ros is not None:
                old.ros.close()
        self.refresh_capabilities()

    @_config_locked
    def load_enabled(self) -> None:
        for record in list(self.records.values()):
            if record.enabled:
                self._load_record(record)
        self.refresh_capabilities()

    @_config_locked
    def refresh_capabilities(self):
        """Capture installed v2 owners and the current directory at one refresh boundary."""
        if self.capability_catalog is None:
            return None
        inputs = []
        for record in self.records.values():
            manifest = record.manifest.action_manifest_v2
            if manifest is None:
                continue
            slot = self.registry.get(record.manifest.id)
            active = slot is not None and slot.plugin is record.plugin
            directory_version = ""
            directory_status = ""
            try:
                manifest_bytes = (record.root / "plugin.json").read_bytes()
                directory_manifest = self._manifest_from_bytes(manifest_bytes)
                self._validate_manifest(directory_manifest)
                directory_version = directory_manifest.version
                if active and record.loaded_manifest_hash != hashlib.sha256(manifest_bytes).hexdigest():
                    directory_status = ("version_changed" if directory_version != record.manifest.version
                                        else "manifest_changed")
                config_path = record.root / "config.json"
                config_bytes = config_path.read_bytes() if config_path.is_file() else None
                if active and record.loaded_config_hash != self._config_hash(config_bytes):
                    directory_status = directory_status or "config_changed"
            except (OSError, ValueError, UnicodeError, TypeError):
                directory_status = "directory_unavailable"
            try:
                snapshot_config = (copy.deepcopy(record.loaded_config) if active and record.loaded_config is not None
                                   else self._load_plugin_config(record))
            except (OSError, ValueError, UnicodeError, TypeError):
                snapshot_config = {}
                directory_status = "directory_unavailable"
            inputs.append(CapabilityInput(
                owner=record.manifest.id,
                generation=slot.generation if active else 0,
                manifest=manifest,
                config=snapshot_config,
                guide=load_observation_guide(record.root, manifest.observation_guide),
                enabled=record.enabled and active and slot.enabled,
                version=record.manifest.version,
                state=slot.state if active else "unloaded",
                directory_version=directory_version,
                directory_status=directory_status,
            ))
        catalog = self.capability_catalog.refresh(inputs)
        if self.on_primitive_owner is not None:
            owners = [(item.owner, self.records[item.owner].plugin) for item in inputs
                      if item.enabled and item.state == "ready" and not item.directory_status
                      and callable(getattr(self.records[item.owner].plugin, "create_primitive_provider", None))]
            if len(owners) == 1:
                owner_id, plugin = owners[0]
                self.on_primitive_owner(plugin, self.registry, owner_id=owner_id)
            else:
                reason = "multiple_primitive_providers" if owners else "primitive_provider_unavailable"
                self.on_primitive_owner(None, self.registry, reason=reason)
        return catalog

    def installed_names(self) -> dict[str, str]:
        with self._config_lock:
            return {pid: record.manifest.name for pid, record in self.records.items()}

    def view_metadata(self) -> dict[str, dict[str, Any]]:
        with self._config_lock:
            return {pid: record.manifest.worldstate for pid, record in self.records.items()
                    if record.manifest.worldstate}

    def list_plugins(self) -> list[dict[str, Any]]:
        return [self._serialize(record) for record in self.records.values()]

    def get_plugin(self, plugin_id: str) -> dict[str, Any]:
        return self._serialize(self._record(plugin_id), include_schema=True)

    @_config_locked
    def update_config(self, plugin_id: str, config: dict[str, Any]) -> dict[str, Any]:
        record = self._record(plugin_id)
        if not isinstance(config, dict):
            raise ValueError("config must be an object")
        merged_config = self._load_plugin_config(record)
        stored_ros = merged_config.get("ros2")
        merged_config.update(config)
        if record.manifest.ros2_ports:
            # ROS bindings have their own revision-checked API.
            if stored_ros is not None: merged_config["ros2"] = stored_ros
            else: merged_config.pop("ros2", None)
        self._validate_config(record, merged_config)
        self._reload_plugin_config(record, merged_config)
        self.event_bus.emit("plugin", "plugin config updated", plugin=plugin_id)
        return self._serialize(record, include_schema=True)

    def _reload_plugin_config(self, record: LocalPluginRecord, config: dict[str, Any]) -> None:
        old_bytes = (record.root / "config.json").read_bytes() if (record.root / "config.json").is_file() else None
        if record.loaded:
            try:
                self.registry.unregister(record.manifest.id)
            except Exception as exc:
                record.status = "blocked"
                record.error = f"plugin stop blocked: {exc}"
                self.refresh_capabilities()
                raise RuntimeError(record.error) from exc
            record.loaded = False
            self._remove_action_owner(record)
            record.plugin = None
            record.module_name = None
            record.loaded_config = None
            record.loaded_config_hash = None
            record.loaded_manifest_hash = None
            record.status = "installed"
        try:
            self._write_plugin_config(record, config)
            if record.enabled:
                self._load_record(record)
                if record.error:
                    raise RuntimeError(record.error)
        except Exception as exc:
            if old_bytes is None:
                try:
                    (record.root / "config.json").unlink()
                except FileNotFoundError:
                    pass
            else:
                (record.root / "config.json").write_bytes(old_bytes)
            record.error = f"config reload failed: {exc}"
            record.status = "fault"
            self.refresh_capabilities()
            raise ValueError(record.error) from exc
        self.refresh_capabilities()

    def update_pubsub(self, plugin_id: str, pubsub: dict[str, Any]) -> dict[str, Any]:
        record = self._record(plugin_id)
        if not isinstance(pubsub, dict):
            raise ValueError("pubsub must be an object")
        config = self._load_plugin_config(record)
        config["pubsub"] = self._normalize_pubsub(record, pubsub)
        return self.update_config(plugin_id, config)

    @_config_locked
    def get_ros2(self, plugin_id: str) -> dict[str, Any]:
        record = self._record(plugin_id)
        raw = self._load_plugin_config(record).get("ros2", {})
        bindings = normalize_bindings(record.manifest.ros2_ports, raw.get("bindings", {}))
        live = record.ros.status()["endpoints"] if record.ros and not record.ros.closed else []
        return {"ports": record.manifest.ros2_ports, "bindings": bindings,
                "revision": int(raw.get("revision", 0)), "endpoints": live,
                "owner_id": record.ros.owner_id if record.ros and not record.ros.closed else None}

    @_config_locked
    def update_ros2(self, plugin_id: str, bindings: dict[str, Any], expected_revision: int) -> dict[str, Any]:
        record = self._record(plugin_id)
        config = self._load_plugin_config(record)
        current = config.get("ros2", {})
        revision = int(current.get("revision", 0))
        if isinstance(expected_revision, bool) or not isinstance(expected_revision, int) or expected_revision != revision:
            raise EnvironmentRevisionConflict("ROS binding revision changed; refresh first")
        normalized = normalize_bindings(record.manifest.ros2_ports, bindings)
        if (record.manifest.action_manifest_v2 is None and record.ros is not None
                and not record.ros.closed):
            record.ros.validate_reconfigure(normalized)
        config["ros2"] = {"bindings": normalized, "revision": revision + 1}
        if record.manifest.action_manifest_v2 is not None:
            self._reload_plugin_config(record, config)
        else:
            self._write_plugin_config(record, config)
            if record.ros is not None and not record.ros.closed:
                record.ros.reconfigure(normalized)
        self.refresh_capabilities()
        result = self.get_ros2(plugin_id)
        applied = all(not b["enabled"] or any(e["port_id"] == name and e["resource_created"] for e in result["endpoints"])
                      for name, b in normalized.items())
        self.event_bus.emit("environment", "plugin ROS bindings updated", plugin_id=plugin_id)
        return {"ok": True, "saved": True, "applied": applied, "ros2": result}

    def list_publishers(self) -> list[dict[str, Any]]:
        return [self._publisher_payload(record) for record in self.records.values() if record.manifest.publishes]

    @_config_locked
    def uninstall(self, plugin_id: str) -> None:
        record = self._record(plugin_id)
        if record.loaded:
            try:
                self.registry.unregister(record.manifest.id)
            except Exception as exc:
                record.status = "blocked"
                record.error = f"plugin stop blocked: {exc}"
                self.refresh_capabilities()
                raise RuntimeError(record.error) from exc
            self._remove_action_owner(record)
            record.loaded = False
            record.plugin = None
            record.module_name = None
            record.loaded_config = None
            record.loaded_config_hash = None
            record.loaded_manifest_hash = None
        self.records.pop(plugin_id, None)
        module_name = f"astrbotex_local_plugin_{plugin_id}"
        for name in tuple(sys.modules):
            if name == module_name or name.startswith(module_name + "."):
                sys.modules.pop(name, None)
        shutil.rmtree(record.root)
        self._save_enabled_state()
        self.refresh_capabilities()
        self.event_bus.emit("plugin", "plugin uninstalled", plugin=plugin_id)
        self.discover()

    @_config_locked
    def set_enabled(self, plugin_id: str, enabled: bool) -> dict[str, Any]:
        record = self._record(plugin_id)
        if enabled:
            previous_enabled = record.enabled
            record.enabled = True
            self._load_record(record)
            if record.error:
                record.enabled = previous_enabled
                self._save_enabled_state()
                self.refresh_capabilities()
                raise ValueError(f"failed to enable plugin: {record.error}")
        else:
            if record.loaded:
                try:
                    self.registry.disable(record.manifest.id)
                except Exception as exc:
                    record.status = "blocked"
                    record.error = f"plugin stop blocked: {exc}"
                    self.refresh_capabilities()
                    raise RuntimeError(record.error) from exc
                record.enabled = False
                record.status = "disabled"
            else:
                record.enabled = False
                record.status = "disabled"
        self._save_enabled_state()
        self.refresh_capabilities()
        self.event_bus.emit(
            "plugin",
            "plugin enabled changed",
            plugin=plugin_id,
            enabled=enabled,
        )
        return self._serialize(record, include_schema=True)

    def _validate_config(self, record: LocalPluginRecord, config: dict[str, Any]) -> None:
        schema = record.config_schema or {}

        def validate_value(path: str, value: Any, value_schema: dict[str, Any]) -> None:
            expected = value_schema.get("type")
            if expected == "object":
                if not isinstance(value, dict):
                    raise ValueError(f"{path} must be an object")
                for key in value_schema.get("required", []):
                    if key not in value:
                        raise ValueError(f"{path}.{key} is required")
                for key, child_schema in value_schema.get("properties", {}).items():
                    if key in value:
                        validate_value(f"{path}.{key}", value[key], child_schema)
            elif expected == "array":
                if not isinstance(value, list):
                    raise ValueError(f"{path} must be an array")
                item_schema = value_schema.get("items", {})
                for index, item in enumerate(value):
                    validate_value(f"{path}[{index}]", item, item_schema)
            elif expected == "boolean":
                if not isinstance(value, bool):
                    raise ValueError(f"{path} must be a boolean")
            elif expected == "integer":
                if not isinstance(value, int) or isinstance(value, bool):
                    raise ValueError(f"{path} must be an integer")
            elif expected == "number":
                if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value):
                    raise ValueError(f"{path} must be a finite number")
            elif expected == "string" and not isinstance(value, str):
                raise ValueError(f"{path} must be a string")

            if "enum" in value_schema and value not in value_schema["enum"]:
                raise ValueError(f"{path} must be one of {value_schema['enum']}")
            if expected in {"integer", "number"}:
                if "minimum" in value_schema and value < value_schema["minimum"]:
                    raise ValueError(f"{path} must be >= {value_schema['minimum']}")
                if "maximum" in value_schema and value > value_schema["maximum"]:
                    raise ValueError(f"{path} must be <= {value_schema['maximum']}")

        validate_value("config", config, schema)

    def install_zip(self, zip_path: Path, *, category: str | None = None) -> dict[str, Any]:
        with zipfile.ZipFile(zip_path) as archive:
            members = archive.infolist()
            self._validate_zip_members(members)
            manifest_member = self._find_manifest_member(members)
            if manifest_member is None:
                raise ValueError("plugin.json not found")
            manifest = self._manifest_from_bytes(archive.read(manifest_member))
            base_prefix = manifest_member.filename.removesuffix("plugin.json").strip("/")
            self._validate_manifest(manifest)
            entry_name = f"{base_prefix}/{manifest.entry}".strip("/")
            if entry_name not in {item.filename.strip("/") for item in members}:
                raise ValueError(f"entry file not found: {manifest.entry}")

            plugin_category = self._normalize_category(category) or self._category_for_manifest(manifest)
            target_root = self.plugins_root / plugin_category
            target_root.mkdir(parents=True, exist_ok=True)
            target = target_root / manifest.id
            if target.exists():
                raise ValueError(f"plugin already exists: {manifest.id}")
            temp = target_root / f".upload_{manifest.id}_{int(time.time())}"
            temp.mkdir(parents=True, exist_ok=False)
            try:
                for item in members:
                    if item.is_dir():
                        continue
                    relative = item.filename.strip("/")
                    if base_prefix:
                        if not relative.startswith(f"{base_prefix}/"):
                            continue
                        relative = relative.removeprefix(f"{base_prefix}/")
                    dest = temp / relative
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(item) as src, dest.open("wb") as out:
                        shutil.copyfileobj(src, out)
                self._load_manifest(temp)
                temp.rename(target)
            except Exception:
                shutil.rmtree(temp, ignore_errors=True)
                raise

        self.discover()
        record = self._record(manifest.id)
        if record.enabled:
            self._load_record(record)
        self.refresh_capabilities()
        self.event_bus.emit("plugin", "plugin installed", plugin=manifest.id)
        return self._serialize(record, include_schema=True)

    def _load_record(self, record: LocalPluginRecord) -> None:
        try:
            if record.loaded:
                slot = self.registry.get(record.manifest.id)
                if slot is None or slot.plugin is not record.plugin:
                    raise RuntimeError("registered plugin instance changed")
                if not slot.enabled:
                    self.registry.enable(record.manifest.id)
                if slot.state != "ready":
                    raise RuntimeError(f"plugin is {slot.state}")
                record.status = "enabled"
                record.error = None
                self.refresh_capabilities()
                return
            manifest_bytes = (record.root / "plugin.json").read_bytes()
            record.manifest = self._load_manifest(record.root, raw=manifest_bytes)
            record.config_schema = self._load_config_schema(record.root, record.manifest)
            manifest_hash = hashlib.sha256(manifest_bytes).hexdigest()
            config_path = record.root / "config.json"
            config_bytes = config_path.read_bytes() if config_path.is_file() else None
            config = json.loads(config_bytes.decode("utf-8")) if config_bytes is not None else {}
            if not isinstance(config, dict):
                config = {}
            loaded_config = copy.deepcopy(config)
            module = self._import_module(record)
            plugin = self._create_plugin(module, record, config=config)
            record.loaded_manifest_hash = manifest_hash
            record.loaded_config_hash = self._config_hash(config_bytes)
            record.loaded_config = loaded_config
            record.binding_cleanup_error = None
            record.plugin = plugin
            record.module_name = module.__name__
            self.registry.register(
                self._runtime_kind(record.manifest),
                plugin,
                enabled=True,
                metadata=self._manifest_dict(record.manifest),
                before_load=(self._before_action_load(record) if record.manifest.action_manifest_v2 else None),
            )
            record.loaded = True
            record.status = "enabled"
            record.error = None
            self.refresh_capabilities()
        except Exception as exc:
            slot = self.registry.get(record.manifest.id)
            retained = slot is not None and slot.plugin is record.plugin
            if not retained and record.ros is not None:
                record.ros.close()
            record.loaded = retained
            record.status = "blocked" if retained else "fault"
            record.error = (str(exc.__cause__)
                            if retained and exc.__cause__ is not None else str(exc))
            if record.binding_cleanup_error:
                record.error += f"; action owner cleanup failed: {record.binding_cleanup_error}"
            if not retained:
                try:
                    self._remove_action_owner(record)
                except Exception as cleanup_error:
                    record.error += f"; action owner cleanup failed: {cleanup_error}"
                record.loaded_config = None
                record.loaded_config_hash = None
                record.loaded_manifest_hash = None
            self.refresh_capabilities()

    def _before_action_load(self, record: LocalPluginRecord):
        def bind(slot):
            if slot.id != record.manifest.id or slot.plugin is not record.plugin:
                raise RuntimeError("action owner slot mismatch")
            binding = OwnerBinding(slot.id, slot.generation)
            service = self._authorization
            if self.action_dispatcher is not None:
                try:
                    self.action_dispatcher.register_owner(binding, slot.actor, record.manifest.action_manifest_v2)
                    record.plugin._astrbotex_context.actions._bind(binding, self.action_dispatcher.report)
                    if service is not None:
                        # The trusted facade is registered with the issuer before the
                        # authorizer is installed, so a plugin can never issue against
                        # a facade the composition layer did not choose.
                        service.register_owner(binding, record.ros)
                        record.plugin._astrbotex_context.actions._bind_authorizer(
                            binding,
                            lambda parent_command_id, port_id, _binding=binding:
                            service.issue(_binding, facade=record.ros,
                                          parent_command_id=parent_command_id,
                                          port_id=port_id))
                except Exception as exc:
                    record.plugin._astrbotex_context.actions._revoke()
                    if service is not None:
                        service.unregister_owner(binding)
                    try:
                        self.action_dispatcher.remove_owner(binding)
                    except Exception as cleanup_error:
                        record.binding_cleanup_error = str(cleanup_error)
                        record.action_binding = binding
                    raise
            record.action_binding = binding
        return bind

    def _remove_action_owner(self, record: LocalPluginRecord) -> None:
        binding = record.action_binding
        if binding is None:
            return
        if self.action_dispatcher is not None:
            record.plugin._astrbotex_context.actions._revoke()
            if self._authorization is not None:
                self._authorization.unregister_owner(binding)
            self.action_dispatcher.remove_owner(binding)
        record.action_binding = None

    def _import_module(self, record: LocalPluginRecord) -> ModuleType:
        entry = (record.root / record.manifest.entry).resolve()
        if record.root.resolve() not in entry.parents and entry != record.root.resolve():
            raise ValueError("entry path escapes plugin root")
        module_name = f"astrbotex_local_plugin_{record.manifest.id}"
        for name in tuple(sys.modules):
            if name == module_name or name.startswith(module_name + "."):
                del sys.modules[name]
        spec = importlib.util.spec_from_file_location(
            module_name, entry, submodule_search_locations=[str(record.root.resolve())])
        if spec is None or spec.loader is None:
            raise ValueError(f"cannot import plugin entry: {record.manifest.entry}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        spec.loader.exec_module(module)
        return module

    def _create_plugin(self, module: ModuleType, record: LocalPluginRecord,
                       *, config: dict[str, Any] | None = None) -> Any:
        if config is None:
            config = self._load_plugin_config(record)
        context = PluginContext(
            plugin_id=record.manifest.id,
            plugin_root=record.root,
            config=config,
            event_bus=self.event_bus,
            topic_bus=self.topic_bus,
            ros=PluginRosFacade(
                plugin_id=record.manifest.id,
                topic_bus=self.topic_bus,
                environment_manager=self.environment_manager,
                ports=record.manifest.ros2_ports,
                bindings=config.get("ros2", {}).get("bindings", {}),
                command_contract=self._contract_seams(),
            ),
        )
        if record.manifest.action_manifest_v2 is not None:
            extensions = getattr(self, "control_extensions", None)
            if extensions is not None:
                context.control_extensions = extensions
                context.control_extension = extensions.require
                context.execution_context = lambda namespace, cmd: extensions.require(namespace).owner_context(
                    record.manifest.id, cmd)
        record.ros = context.ros
        factory = getattr(module, "create_plugin", None)
        if callable(factory):
            try:
                plugin = factory(context)
            except TypeError:
                plugin = factory()
        else:
            plugin_cls = getattr(module, "Plugin", None) or getattr(module, "Main", None)
            if plugin_cls is None:
                raise ValueError("main.py must expose create_plugin(), Plugin, or Main")
            try:
                plugin = plugin_cls(context)
            except TypeError:
                plugin = plugin_cls()
        plugin._astrbotex_ros = context.ros
        plugin._astrbotex_context = context
        plugin.id = record.manifest.id
        plugin.name = record.manifest.name
        return plugin

    def _runtime_kind(self, manifest: PluginManifest) -> str:
        if manifest.action_manifest_v2 is not None:
            return ACTION_OWNER_RUNTIME_KIND
        for capability in manifest.provides:
            if capability in RUNTIME_KIND_BY_CAPABILITY:
                return RUNTIME_KIND_BY_CAPABILITY[capability]
        return manifest.provides[0]

    def _serialize(self, record: LocalPluginRecord, *, include_schema: bool = False) -> dict[str, Any]:
        manifest = record.manifest
        slot = self.registry.get(manifest.id)
        actor_error = slot.actor.last_error if slot is not None else None
        payload = {
            "id": manifest.id,
            "name": manifest.name,
            "category": record.category,
            "version": manifest.version,
            "description": manifest.description,
            "author": manifest.author,
            "provides": manifest.provides,
            "requires": manifest.requires,
            "publishes": [self._topic_dict(item) for item in manifest.publishes],
            "subscribes": [self._topic_dict(item) for item in manifest.subscribes],
            "actions": [self._action_dict(item) for item in manifest.actions],
            "pubsub": self._pubsub_payload(record),
            "ros2": self.get_ros2(manifest.id),
            "enabled": record.enabled,
            "loaded": record.loaded,
            "status": "fault" if actor_error else record.status,
            "error": actor_error or record.error,
            "thread": {
                "name": slot.actor.thread_name,
                "alive": slot.actor.alive,
                "last_error": slot.actor.last_error,
            }
            if slot is not None
            else None,
            "cover_url": f"/api/plugins/{manifest.id}/cover" if manifest.cover else None,
            "dashboard_url": f"/api/plugins/{manifest.id}/dashboard" if manifest.dashboard else None,
            "path": str(record.root),
        }
        if manifest.action_manifest_v2 is not None:
            payload["action_manifest_v2"] = manifest.action_manifest_v2.to_dict()
            payload["v2_optional_topics"] = dict(manifest.v2_optional_topics)
            payload["observation_guide"] = load_observation_guide(record.root, manifest.action_manifest_v2.observation_guide)
        if include_schema:
            payload["config_schema"] = record.config_schema
            payload["config"] = self._load_plugin_config(record)
        return payload

    def _load_manifest(self, root: Path, *, raw: bytes | None = None) -> PluginManifest:
        manifest_path = root / "plugin.json"
        if not manifest_path.is_file():
            raise ValueError("missing plugin.json")
        raw = manifest_path.read_bytes() if raw is None else raw
        manifest = self._manifest_from_bytes(raw)
        self._validate_manifest(manifest)
        entry_path = (root / manifest.entry).resolve()
        if not entry_path.is_file():
            raise ValueError(f"entry file not found: {manifest.entry}")
        if manifest.config_schema and not (root / manifest.config_schema).is_file():
            raise ValueError(f"config_schema not found: {manifest.config_schema}")
        if manifest.cover and not (root / manifest.cover).is_file():
            raise ValueError(f"cover not found: {manifest.cover}")
        if manifest.dashboard and not (root / manifest.dashboard).is_file():
            raise ValueError(f"dashboard not found: {manifest.dashboard}")
        if manifest.action_manifest_v2 and manifest.action_manifest_v2.observation_guide:
            guide = load_observation_guide(root, manifest.action_manifest_v2.observation_guide)
            if guide["status"] == "rejected":
                raise ValueError(f"invalid observation guide: {guide['reason']}")
        return manifest

    def _manifest_from_bytes(self, raw: bytes) -> PluginManifest:
        def unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
            result: dict[str, Any] = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError(f"duplicate manifest key: {key}")
                result[key] = value
            return result

        data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_pairs)
        if not isinstance(data, dict):
            raise ValueError("plugin.json must be an object")
        action_projection = {key: data[key] for key in
                             ("id", "action_api_version", "actions", "observation_sources",
                              "observation_guide", "provides") if key in data}
        optional_topics: dict[str, str] = {}
        if "action_api_version" in data and isinstance(data.get("actions"), list):
            projected_actions = []
            for item in data["actions"]:
                if not isinstance(item, dict):
                    projected_actions.append(item)
                    continue
                if "topic" in item:
                    if (not isinstance(item["topic"], str) or not item["topic"].strip()
                            or len(item["topic"]) > 256):
                        raise ValueError("invalid optional v2 topic")
                    optional_topics[item.get("action_id", "")] = item["topic"]
                projected_actions.append({key: value for key, value in item.items() if key != "topic"})
            action_projection["actions"] = projected_actions
        from astrbot_ex.worldstate.projection import parse_view_metadata
        usable_ports = action_projection["ros2_ports"] = parse_ports(data.get("ros2"))
        return PluginManifest(
            id=str(data.get("id", "")).strip(),
            name=str(data.get("name", "")).strip(),
            version=str(data.get("version", "")).strip(),
            entry=str(data.get("entry", "main.py")).strip(),
            provides=[str(item) for item in data.get("provides", [])],
            description=str(data.get("description", "")).strip(),
            author=str(data.get("author", "")).strip(),
            requires=[str(item) for item in data.get("requires", [])],
            config_schema=(
                str(data["config_schema"]).strip()
                if data.get("config_schema")
                else None
            ),
            enabled_default=bool(data.get("enabled_default", False)),
            cover=str(data["cover"]).strip() if data.get("cover") else None,
            dashboard=str(data["dashboard"]).strip() if data.get("dashboard") else None,
            voice_dashboard=data.get("voice_dashboard", False),
            worldstate=parse_view_metadata(data.get("worldstate", {}), data.get("id")),
            publishes=self._parse_topics(data.get("publishes", [])),
            subscribes=self._parse_topics(data.get("subscribes", [])),
            actions=(self._parse_actions(data.get("actions", [])) if "action_api_version" not in data else []),
            ros2_ports=usable_ports,
            action_manifest_v2=(parse_action_manifest(action_projection, owner=data.get("id", ""))
                                if "action_api_version" in data else None),
            v2_optional_topics=optional_topics,
        )

    def _validate_manifest(self, manifest: PluginManifest) -> None:
        if type(manifest.voice_dashboard) is not bool:
            raise ValueError("voice_dashboard must be a boolean")
        if not manifest.id.replace("_", "").replace("-", "").isalnum():
            raise ValueError("plugin id must only contain letters, numbers, '_' or '-'")
        if not manifest.name:
            raise ValueError("plugin name is required")
        if not manifest.version:
            raise ValueError("plugin version is required")
        if not manifest.entry or manifest.entry.startswith("/") or ".." in Path(manifest.entry).parts:
            raise ValueError("invalid entry path")
        if not manifest.provides:
            raise ValueError("provides must not be empty")
        unknown = [item for item in manifest.provides if item not in ALLOWED_PLUGIN_TYPES]
        if unknown:
            raise ValueError(f"unsupported provides: {', '.join(unknown)}")
        if manifest.action_manifest_v2 is not None and ACTION_OWNER_CAPABILITY not in manifest.provides:
            raise ValueError("v2 actions require action_owner capability")
        self._validate_topics(manifest.id, manifest.publishes)
        self._validate_topics(manifest.id, manifest.subscribes, require_prefix=False)
        self._validate_actions(manifest.id, manifest.actions)

    def _load_config_schema(self, root: Path, manifest: PluginManifest) -> dict[str, Any] | None:
        if not manifest.config_schema:
            return None
        return json.loads((root / manifest.config_schema).read_text(encoding="utf-8"))

    @staticmethod
    def _config_hash(raw: bytes | None) -> str:
        return hashlib.sha256(b"\x01" + raw if raw is not None else b"\x00").hexdigest()

    def _load_plugin_config(self, record: LocalPluginRecord) -> dict[str, Any]:
        config_path = record.root / "config.json"
        if not config_path.is_file():
            return {}
        data = json.loads(config_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}

    def _write_plugin_config(self, record: LocalPluginRecord, config: dict[str, Any]) -> None:
        config_path = record.root / "config.json"
        temporary = config_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(config, indent=2, ensure_ascii=False), encoding="utf-8")
        temporary.replace(config_path)

    def _load_state(self) -> dict[str, bool]:
        if not self.state_path.is_file():
            return {}
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {}
        enabled = data.get("enabled_plugins", {})
        return enabled if isinstance(enabled, dict) else {}

    def _save_enabled_state(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "enabled_plugins": {
                plugin_id: record.enabled for plugin_id, record in self.records.items()
            }
        }
        self.state_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    def _record(self, plugin_id: str) -> LocalPluginRecord:
        try:
            return self.records[plugin_id]
        except KeyError as exc:
            raise KeyError(f"unknown plugin: {plugin_id}") from exc

    def _category_for_manifest(self, manifest: PluginManifest) -> str:
        for capability in manifest.provides:
            category = DEFAULT_CATEGORY_BY_CAPABILITY.get(capability)
            if category:
                return category
        return "special"

    def _normalize_category(self, category: str | None) -> str | None:
        if category is None:
            return None
        value = category.strip().lower()
        if value not in PLUGIN_CATEGORIES:
            raise ValueError(f"unsupported plugin category: {category}")
        return value

    def _discover_plugin_dir(self, root: Path, category_hint: str | None, state: dict[str, bool]) -> None:
        try:
            manifest = self._load_manifest(root)
            category = category_hint or self._category_for_manifest(manifest)
            enabled = bool(state.get(manifest.id, manifest.enabled_default))
            self.records[manifest.id] = LocalPluginRecord(
                manifest=manifest,
                root=root,
                category=category,
                enabled=enabled,
                config_schema=self._load_config_schema(root, manifest),
            )
        except Exception as exc:
            fallback_id = root.name
            self.records[fallback_id] = LocalPluginRecord(
                manifest=PluginManifest(
                    id=fallback_id,
                    name=fallback_id,
                    version="0.0.0",
                    entry="main.py",
                    provides=[],
                ),
                root=root,
                category=category_hint or "special",
                enabled=False,
                status="fault",
                error=str(exc),
            )

    def _manifest_dict(self, manifest: PluginManifest) -> dict[str, Any]:
        result = {
            "id": manifest.id,
            "name": manifest.name,
            "version": manifest.version,
            "description": manifest.description,
            "author": manifest.author,
            "provides": manifest.provides,
            "requires": manifest.requires,
            "voice_dashboard": manifest.voice_dashboard,
            "publishes": [self._topic_dict(item) for item in manifest.publishes],
            "subscribes": [self._topic_dict(item) for item in manifest.subscribes],
            "actions": [self._action_dict(item) for item in manifest.actions],
            "ros2": {"schema_version": 1, "ports": manifest.ros2_ports},
        }
        if manifest.worldstate:
            result["worldstate"] = manifest.worldstate
        if manifest.action_manifest_v2 is not None:
            result["action_manifest_v2"] = manifest.action_manifest_v2.to_dict()
            result["v2_optional_topics"] = dict(manifest.v2_optional_topics)
        return result

    def _find_manifest_member(self, members: list[zipfile.ZipInfo]) -> zipfile.ZipInfo | None:
        candidates = [item for item in members if item.filename.strip("/").endswith("plugin.json")]
        root_candidates = [item for item in candidates if item.filename.strip("/") == "plugin.json"]
        if root_candidates:
            return root_candidates[0]
        direct = [item for item in candidates if len(Path(item.filename.strip("/")).parts) == 2]
        return direct[0] if len(direct) == 1 else None

    def _validate_zip_members(self, members: list[zipfile.ZipInfo]) -> None:
        for item in members:
            path = Path(item.filename.strip("/"))
            if item.filename.startswith("/") or ".." in path.parts:
                raise ValueError(f"unsafe zip path: {item.filename}")

    def _parse_topics(self, raw_items: Any) -> list[TopicDeclaration]:
        items: list[TopicDeclaration] = []
        if not isinstance(raw_items, list):
            return items
        for raw in raw_items:
            if isinstance(raw, str):
                topic = raw.strip()
                if topic:
                    items.append(TopicDeclaration(topic=topic, label=topic, schema=""))
                continue
            if not isinstance(raw, dict):
                continue
            topic = str(raw.get("topic", "")).strip()
            if not topic:
                continue
            label = str(raw.get("label", "")).strip() or topic
            schema = str(raw.get("schema", "")).strip()
            fields = raw.get("fields", [])
            from astrbot_ex.worldstate.projection import FIELD
            if (not isinstance(fields, list) or len(fields) > 512 or
                    any(not isinstance(path, str) or len(path) > 256 or not FIELD.fullmatch(path) for path in fields)):
                raise ValueError("invalid topic field declarations")
            items.append(TopicDeclaration(topic=topic, label=label, schema=schema, fields=tuple(fields)))
        return items

    def _parse_actions(self, raw_items: Any) -> list[ActionDeclaration]:
        items: list[ActionDeclaration] = []
        if not isinstance(raw_items, list):
            return items
        for raw in raw_items:
            if not isinstance(raw, dict):
                continue
            action_id = str(raw.get("action_id", raw.get("id", ""))).strip()
            topic = str(raw.get("topic", "")).strip()
            if action_id and not topic:
                raise ValueError(f"legacy action topic is required: {action_id}")
            if not action_id or not topic:
                continue
            schema = raw.get("schema", {"type": "object", "properties": {}})
            prompt = raw.get("prompt", "")
            if not isinstance(prompt, str) or len(prompt) > 4000:
                raise ValueError(f"invalid action prompt: {action_id}")
            items.append(
                ActionDeclaration(
                    action_id=action_id,
                    topic=topic,
                    description=str(raw.get("description", "")).strip(),
                    schema=schema if isinstance(schema, dict) else {"type": "object", "properties": {}},
                    requires_blocks=[str(item) for item in raw.get("requires_blocks", [])],
                    requires_runtime_state=[str(item) for item in raw.get("requires_runtime_state", [])],
                    danger=str(raw.get("danger", "low")).strip() or "low",
                    prompt=prompt.strip(),
                )
            )
        return items

    def _validate_topics(self, plugin_id: str, items: list[TopicDeclaration], *, require_prefix: bool = True) -> None:
        seen: set[str] = set()
        for item in items:
            if not item.topic:
                raise ValueError("topic must not be empty")
            if item.topic in seen:
                raise ValueError(f"duplicate topic declaration: {item.topic}")
            seen.add(item.topic)
            if require_prefix and not item.topic.startswith(f"{plugin_id}."):
                raise ValueError(f"publish topic must start with '{plugin_id}.': {item.topic}")

    def _validate_actions(self, plugin_id: str, items: list[ActionDeclaration]) -> None:
        seen: set[str] = set()
        for item in items:
            if not item.action_id.replace("_", "").replace("-", "").replace(".", "").isalnum():
                raise ValueError(f"invalid action_id: {item.action_id}")
            if item.action_id in seen:
                raise ValueError(f"duplicate action declaration: {item.action_id}")
            seen.add(item.action_id)
            if not item.topic.startswith(f"{plugin_id}."):
                raise ValueError(f"action topic must start with '{plugin_id}.': {item.topic}")
            if item.schema.get("type", "object") != "object":
                raise ValueError(f"action schema must be an object schema: {item.action_id}")

    def _topic_dict(self, item: TopicDeclaration) -> dict[str, Any]:
        return {
            "topic": item.topic,
            "label": item.label or item.topic,
            "schema": item.schema,
            **({"fields": list(item.fields)} if item.fields else {}),
        }

    def _action_dict(self, item: ActionDeclaration) -> dict[str, Any]:
        return {
            "action_id": item.action_id,
            "topic": item.topic,
            "description": item.description,
            "schema": item.schema,
            "requires_blocks": item.requires_blocks,
            "requires_runtime_state": item.requires_runtime_state,
            "danger": item.danger,
            **({"prompt": item.prompt} if item.prompt else {}),
        }

    def _pubsub_payload(self, record: LocalPluginRecord) -> dict[str, Any]:
        config = self._load_plugin_config(record)
        raw = config.get("pubsub", {})
        if not isinstance(raw, dict):
            raw = {}
        normalized = self._normalize_pubsub(record, raw, strict=False)
        return normalized

    def _normalize_pubsub(
        self,
        record: LocalPluginRecord,
        raw: dict[str, Any],
        *,
        strict: bool = True,
    ) -> dict[str, Any]:
        publishes = {item.topic for item in record.manifest.publishes}
        publish_enabled = bool(raw.get("publish_enabled", False))
        enabled_topics: list[str] = []
        for item in raw.get("enabled_topics", []):
            topic = str(item).strip()
            if not topic:
                continue
            if topic not in publishes:
                if strict:
                    raise ValueError(f"unknown publish topic for {record.manifest.id}: {topic}")
                continue
            enabled_topics.append(topic)

        subscriptions: list[dict[str, str]] = []
        for item in raw.get("subscriptions", []):
            if not isinstance(item, dict):
                continue
            plugin_id = str(item.get("plugin_id", "")).strip()
            topic = str(item.get("topic", "")).strip()
            if not plugin_id or not topic:
                continue
            subscriptions.append({"plugin_id": plugin_id, "topic": topic})

        return {
            "publish_enabled": publish_enabled,
            "enabled_topics": enabled_topics,
            "subscriptions": subscriptions,
        }

    def _publisher_payload(self, record: LocalPluginRecord) -> dict[str, Any]:
        pubsub = self._pubsub_payload(record)
        return {
            "plugin_id": record.manifest.id,
            "name": record.manifest.name,
            "category": record.category,
            "enabled": record.enabled,
            "publish_enabled": pubsub.get("publish_enabled", False),
            "topics": [
                {
                    **self._topic_dict(item),
                    "enabled": item.topic in set(pubsub.get("enabled_topics", [])),
                }
                for item in record.manifest.publishes
            ],
        }
