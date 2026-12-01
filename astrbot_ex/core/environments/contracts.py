"""ROS declarations and bindings; importing this module never imports ROS."""
from __future__ import annotations
import copy
import math
import re

TYPE_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]*/msg/[A-Za-z][A-Za-z0-9_]*\Z")
INTERFACE_TYPE = re.compile(r"[A-Za-z][A-Za-z0-9_]*/(?:msg|action|srv)/[A-Za-z][A-Za-z0-9_]*\Z")
TOKEN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
#: Step 2: action ids a controlled-port declaration may name.
ACTION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")
#: Step 2: the exact key sets of a ``controlled`` declaration, nothing more.
CONTROLLED_KEYS = frozenset(("enabled", "actions"))
CONTROLLED_ACTION_KEYS = frozenset(("action_id", "resources"))
CONTROLLED_MAX_RESOURCES = 256
CONTROLLED_TEXT_LIMIT = 128
PRESETS = {
    "sensor_data": {"reliability": "best_effort", "durability": "volatile", "history": "keep_last", "depth": 5},
    "reliable_volatile": {"reliability": "reliable", "durability": "volatile", "history": "keep_last", "depth": 10},
}
DIAGNOSTICS_MODES = ("off", "periodic")
DIAGNOSTICS_DEFAULTS = {"mode": "off", "startup_grace_sec": 10.0, "stale_after_sec": 5.0}

def integer(value, label, minimum, maximum):
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise ValueError(f"{label} must be an integer in [{minimum}, {maximum}]")
    return value

def number(value, label, minimum, maximum):
    """Finite int/float in range; booleans are rejected rather than coerced."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a finite number")
    result = float(value)
    if not math.isfinite(result) or not minimum <= result <= maximum:
        raise ValueError(f"{label} must be in [{minimum}, {maximum}]")
    return result

def diagnostics_policy(raw=None, direction="subscribe"):
    """C01 §1: policy lives in the manifest, defaults to off, periodic is subscribe-only."""
    if raw is None: raw = {}
    if not isinstance(raw, dict): raise ValueError("diagnostics must be an object")
    unknown = set(raw) - set(DIAGNOSTICS_DEFAULTS)
    if unknown: raise ValueError(f"unsupported diagnostics fields: {sorted(unknown)}")
    mode = raw.get("mode", DIAGNOSTICS_DEFAULTS["mode"])
    if mode not in DIAGNOSTICS_MODES: raise ValueError(f"invalid diagnostics mode: {mode}")
    if mode == "periodic" and direction != "subscribe":
        raise ValueError("diagnostics.mode=periodic is only allowed for subscribe ports")
    return {
        "mode": mode,
        "startup_grace_sec": number(raw.get("startup_grace_sec", DIAGNOSTICS_DEFAULTS["startup_grace_sec"]), "diagnostics.startup_grace_sec", 0.0, 300.0),
        "stale_after_sec": number(raw.get("stale_after_sec", DIAGNOSTICS_DEFAULTS["stale_after_sec"]), "diagnostics.stale_after_sec", 0.2, 300.0),
    }

def topic_name(value):
    if not isinstance(value, str) or not value or value.endswith("/") or "//" in value:
        raise ValueError("ROS topic must be a nonempty topic name")
    if any(not TOKEN.fullmatch(part) or "__" in part for part in value.lstrip("/").split("/")):
        raise ValueError(f"invalid ROS topic: {value}")
    return value

def qos_config(raw=None, preset="reliable_volatile"):
    if raw is None: raw = {}
    if not isinstance(raw, dict): raise ValueError("qos must be an object")
    unknown = set(raw) - {"preset", "depth", "reliability", "durability", "history"}
    if unknown: raise ValueError(f"unsupported QoS fields: {sorted(unknown)}")
    preset = raw.get("preset", preset)
    if preset not in PRESETS: raise ValueError(f"unknown QoS preset: {preset}")
    result = {"preset": preset, **PRESETS[preset], **raw}
    integer(result["depth"], "qos.depth", 1, 1024)
    for key, choices in (("reliability", ("reliable", "best_effort")), ("durability", ("volatile", "transient_local")), ("history", ("keep_last",))):
        if result[key] not in choices: raise ValueError(f"invalid qos.{key}: {result[key]}")
    return result

#: Step 2: distinguishes "the port declared no ``controlled`` field" from an explicit
#: ``controlled: null``. An absent field keeps the legacy behaviour; an explicit null is
#: a malformed declaration and must be refused on every direction.
_CONTROLLED_ABSENT = object()

def controlled_policy(raw, name, direction):
    """B03 step 2: an explicit per-port allow-list of actions and their resources.

    A port declares which action ids it may carry and which resources each action
    needs. Nothing is granted implicitly: an *absent* declaration normalises to
    ``{"enabled": False, "actions": {}}``, and enabling a port with no actions means
    "controlled, but authorised to do nothing". ``actions`` normalises to a dict
    ``action_id -> list(resources)`` so an endpoint can look one up directly; it stays a
    list rather than a tuple because the normalised declaration is validated as bounded
    JSON when the manifest loads.

    ``_CONTROLLED_ABSENT`` marks a port that never mentioned the field. Any supplied
    value must be a well-formed object, so ``controlled: null`` is refused rather than
    being silently downgraded to a legacy, uncontrolled port.
    """
    if raw is _CONTROLLED_ABSENT:
        return {"enabled": False, "actions": {}}
    if not isinstance(raw, dict):
        raise ValueError(f"{name}: controlled must be an object")
    keys = set(raw)
    if keys != CONTROLLED_KEYS:
        missing = sorted(CONTROLLED_KEYS - keys)
        unknown = sorted(keys - CONTROLLED_KEYS)
        detail = []
        if unknown: detail.append(f"unknown {unknown}")
        if missing: detail.append(f"missing {missing}")
        raise ValueError(f"{name}: controlled must have exactly enabled and actions ({', '.join(detail)})")
    enabled = raw["enabled"]
    if not isinstance(enabled, bool):
        raise ValueError(f"{name}: controlled.enabled must be a boolean")
    actions = raw["actions"]
    # The normalised output is a dict (``action_id -> list(resources)``) and
    # ``parse_ports`` keeps it, so the same declaration is parsed again on the real
    # load path (manifest parse, then facade construction). Accepting our own output
    # keeps that path idempotent instead of making every controlled port unloadable.
    if isinstance(actions, dict):
        entries = []
        for action_id, resources in actions.items():
            # A normalised table always holds sequences; a bare string would silently
            # explode into characters, so it is a malformed declaration.
            if isinstance(resources, (str, bytes)) or not isinstance(resources, (list, tuple)):
                raise ValueError(f"{name}: controlled.actions values must be arrays of resources")
            entries.append({"action_id": action_id, "resources": list(resources)})
    elif isinstance(actions, list):
        entries = actions
    else:
        raise ValueError(f"{name}: controlled.actions must be an array")
    catalog = {}
    for index, entry in enumerate(entries):
        label = f"{name}.controlled.actions[{index}]"
        if not isinstance(entry, dict):
            raise ValueError(f"{label} must be an object")
        entry_keys = set(entry)
        if entry_keys != CONTROLLED_ACTION_KEYS:
            raise ValueError(f"{label} must have exactly action_id and resources")
        action_id = entry["action_id"]
        if not isinstance(action_id, str) or not ACTION_ID.fullmatch(action_id):
            raise ValueError(f"{label}.action_id must match [A-Za-z0-9][A-Za-z0-9_.:-]{{0,127}}")
        if action_id in catalog:
            raise ValueError(f"{label}: duplicate action_id {action_id}")
        resources = entry["resources"]
        if not isinstance(resources, list) or not 1 <= len(resources) <= CONTROLLED_MAX_RESOURCES:
            raise ValueError(f"{label}.resources must list 1..{CONTROLLED_MAX_RESOURCES} resources")
        for resource in resources:
            if not isinstance(resource, str) or not resource or len(resource) > CONTROLLED_TEXT_LIMIT:
                raise ValueError(f"{label}.resources must be nonempty strings of at most {CONTROLLED_TEXT_LIMIT} characters")
        if len(set(resources)) != len(resources):
            raise ValueError(f"{label}.resources must be unique")
        # A list, not a tuple: the normalised declaration travels into the plugin
        # manifest, which is validated as bounded JSON. Tuples are not JSON and would
        # turn every controlled-port plugin into ``invalid_type`` at load time.
        catalog[action_id] = list(resources)
    if direction != "action" and (enabled or catalog):
        # Only the empty policy may appear on a non-action port. ``parse_ports`` always
        # writes the normalised field, so the empty placeholder must survive a re-parse;
        # anything that would actually grant control on a non-action port is refused.
        raise ValueError(f"{name}: only action ports can be controlled, not {direction}")
    if direction != "action":
        return {"enabled": False, "actions": {}}
    return {"enabled": enabled, "actions": catalog}

def parse_ports(raw):
    if raw is None: raw = {}
    if not isinstance(raw, dict): raise ValueError("ros2 declaration must be an object")
    if raw.get("schema_version", 1) != 1: raise ValueError("unsupported ros2 schema_version")
    ports = raw.get("ports", [])
    if not isinstance(ports, list): raise ValueError("ros2.ports must be an array")
    result, seen = [], set()
    for item in ports:
        if not isinstance(item, dict): raise ValueError("ROS port must be an object")
        port = copy.deepcopy(item)
        name = port.get("id", "")
        if not isinstance(name, str) or not TOKEN.fullmatch(name) or name in seen:
            raise ValueError(f"invalid or duplicate ROS port id: {name}")
        seen.add(name)
        if port.get("direction") not in ("subscribe", "publish", "action", "service"): raise ValueError(f"{name}: invalid direction")
        direction = port["direction"]
        kind = {"action": "action", "service": "srv"}.get(direction, "msg")
        types = port.get("message_types")
        if not isinstance(types, list) or not types or any(not isinstance(t, str) or not INTERFACE_TYPE.fullmatch(t) or t.split('/')[1] != kind for t in types):
            raise ValueError(f"{name}: message_types must list package/{kind}/Type")
        safety_stop = port.get("safety_stop", False)
        if not isinstance(safety_stop, bool) or (safety_stop and direction != "service"):
            raise ValueError(f"{name}: safety_stop is only supported by service ports")
        if direction in ("action", "service"):
            port["safety_stop"] = safety_stop
            port["response_timeout_sec"] = number(port.get("response_timeout_sec", 60.0), f"{name}.response_timeout_sec", 0.1, 3600.0)
        port["default_topic"] = topic_name(port.get("default_topic", "/" + name))
        # Declaring nothing keeps legacy manifests working; policy is never a binding field.
        port["diagnostics"] = diagnostics_policy(port.get("diagnostics"), port["direction"])
        # Step 2: this function keeps unknown port fields, so the controlled-policy
        # declaration must be validated here explicitly instead of relying on a whitelist.
        # An absent field is legacy-compatible; an explicit null is malformed.
        port["controlled"] = controlled_policy(port.get("controlled", _CONTROLLED_ABSENT),
                                               name, direction)
        port.setdefault("execution_lane", "sensor" if direction == "subscribe" else ("control" if direction in ("action", "service") else "general"))
        if port["execution_lane"] not in ("sensor", "control", "general"): raise ValueError(f"{name}: invalid lane")
        gate = port.setdefault("requires_runtime_running", port["execution_lane"] == "control")
        if not isinstance(gate, bool): raise ValueError(f"{name}: invalid runtime gate")
        if direction == "action" and not gate:
            raise ValueError(f"{name}: action goals require the runtime gate")
        port.setdefault("qos_preset", "sensor_data" if port["direction"] == "subscribe" else "reliable_volatile")
        qos_config(preset=port["qos_preset"])
        queue = port.setdefault("queue", {})
        if not isinstance(queue, dict): raise ValueError(f"{name}: queue must be an object")
        queue.setdefault("capacity", 1)
        queue.setdefault("overflow", "keep_latest" if port["direction"] == "subscribe" else "reject_new")
        queue.setdefault("max_age_ms", 200 if gate else 0)
        queue.setdefault("max_message_bytes", 8 * 1024 * 1024)
        queue.setdefault("max_bytes", 16 * 1024 * 1024)
        integer(queue["capacity"], f"{name}.queue.capacity", 1, 1024)
        integer(queue["max_age_ms"], f"{name}.queue.max_age_ms", 0, 3600000)
        integer(queue["max_message_bytes"], f"{name}.queue.max_message_bytes", 1, 1024 ** 3)
        integer(queue["max_bytes"], f"{name}.queue.max_bytes", 1, 1024 ** 3)
        if queue["max_message_bytes"] > queue["max_bytes"]:
            raise ValueError(f"{name}: max_message_bytes exceeds queue byte budget")
        if gate and queue["max_age_ms"] == 0: raise ValueError(f"{name}: control outputs require a finite max_age_ms")
        if queue["overflow"] not in ("keep_latest", "reject_new"): raise ValueError(f"{name}: invalid overflow policy")
        if direction in ("action", "service") and queue["overflow"] != "reject_new":
            raise ValueError(f"{name}: command queues must reject_new, never silently replace requests")
        result.append(port)
    return result

def normalize_bindings(ports, raw=None):
    if raw is None: raw = {}
    if not isinstance(raw, dict): raise ValueError("ROS bindings must be an object")
    unknown = set(raw) - {p["id"] for p in ports}
    if unknown: raise ValueError(f"undeclared ROS ports: {sorted(unknown)}")
    result = {}
    for port in ports:
        value = raw.get(port["id"], {})
        if not isinstance(value, dict): raise ValueError("ROS binding must be an object")
        if set(value) - {"enabled", "topic", "message_type", "qos"}: raise ValueError("unknown ROS binding field")
        enabled = value.get("enabled", port["direction"] == "subscribe")
        if not isinstance(enabled, bool): raise ValueError("binding.enabled must be boolean")
        msg_type = value.get("message_type", port["message_types"][0])
        if msg_type not in port["message_types"]: raise ValueError(f'{port["id"]}: unsupported message_type')
        qos = qos_config(value.get("qos"), port["qos_preset"])
        if port["requires_runtime_running"] and qos["durability"] != "volatile":
            raise ValueError("control outputs require volatile durability")
        result[port["id"]] = {"enabled": enabled, "topic": topic_name(value.get("topic", port["default_topic"])), "message_type": msg_type, "qos": qos}
    return result

def environment_config(raw, base=None):
    if not isinstance(raw, dict): raise ValueError("ros2 config must be an object")
    defaults = {"domain_id": 0, "namespace": "/astrbotex", "node_name": "environment", "discovery_interval_sec": 1.0, "statistics_interval_sec": 1.0, "include_hidden_topics": False}
    if set(raw) - set(defaults): raise ValueError("unsupported environment config field")
    result = {**defaults, **(base or {}), **raw}
    integer(result["domain_id"], "domain_id", 0, 232)
    namespace = result["namespace"]
    if namespace != "/":
        topic_name(namespace)
        if not namespace.startswith("/"): raise ValueError("namespace must be absolute")
    if not isinstance(result["node_name"], str) or not TOKEN.fullmatch(result["node_name"]): raise ValueError("invalid node_name")
    for key in ("discovery_interval_sec", "statistics_interval_sec"):
        val = result[key]
        if isinstance(val, bool) or not isinstance(val, (float, int)) or not math.isfinite(val) or not 0.2 <= val <= 60:
            raise ValueError(f"{key} must be in [0.2, 60]")
    if not isinstance(result["include_hidden_topics"], bool): raise ValueError("include_hidden_topics must be boolean")
    return result
