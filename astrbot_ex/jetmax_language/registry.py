"""Load declared capabilities and compare them with real EX action-owner contracts."""
from dataclasses import dataclass
from pathlib import Path

from astrbot_ex.core.actions.models import check_schema_supported, parse_action_manifest
import re
from astrbot_ex.core.environments.contracts import TOKEN, parse_ports, topic_name

INTERFACE_TYPE = re.compile(r"[A-Za-z][A-Za-z0-9_]*/(?:msg|action|srv)/[A-Za-z][A-Za-z0-9_]*\Z")

from .catalog import FrozenCatalog
from .skills import canonical, digest, read_json, read_text_resource, resource_file, wire_ref


DEFAULT_ROOT = Path(__file__).resolve().parents[2] / "resources" / "jetmax_control"


def owner_ports(raw):
    """Expose native declarations to the catalog while keeping unsupported ports out of the Topic SDK."""
    declaration = raw.get("ros2") or {}
    try:
        supported = parse_ports(declaration)
    except ValueError:
        ports = declaration.get("ports", [])
        if not isinstance(ports, list) or any(not isinstance(p, dict) for p in ports):
            raise
        topics = [p for p in ports if p.get("direction") in {"publish", "subscribe"}]
        supported = parse_ports(dict(declaration, ports=topics))
        ids = {p["id"] for p in supported}
        native = []
        for port in ports:
            direction = port.get("direction")
            if direction in {"publish", "subscribe"}:
                continue
            name, types = port.get("id"), port.get("message_types")
            family = {"action": "action", "service": "srv"}.get(direction)
            if (not family or not isinstance(name,str) or not TOKEN.fullmatch(name) or name in ids
                    or not isinstance(types,list) or len(types)!=1 or not isinstance(types[0],str)
                    or not INTERFACE_TYPE.fullmatch(types[0]) or types[0].split("/")[1] != family
                    or port.get("execution_lane") != "control" or port.get("requires_runtime_running") is not True
                    or not topic_name(port.get("default_topic")).startswith("/")):
                raise ValueError("invalid native control declaration")
            ids.add(name)
            native.append(port)
        return supported, supported + native
    return supported, supported


def _manifest(raw):
    if hasattr(raw, "ros2_ports") and hasattr(raw, "actions"):
        return parse_action_manifest(raw.to_dict(), owner=raw.id)
    if not isinstance(raw, dict):
        raw = read_json(Path(raw))
    keys = ("id", "action_api_version", "actions", "provides", "observation_sources", "observation_guide")
    projection = {key: raw[key] for key in keys if key in raw}
    _, projection["ros2_ports"] = owner_ports(raw)
    # EX permits an optional legacy topic alongside a v2 action declaration.
    projected = []
    for action in projection["actions"]:
        declaration = dict(action)
        if "topic" in declaration:
            topic = declaration.pop("topic")
            if not isinstance(topic, str) or not topic.strip() or len(topic) > 256:
                raise ValueError("invalid optional v2 topic")
        projected.append(declaration)
    projection["actions"] = projected
    return parse_action_manifest(projection, owner=raw["id"])


def _adapters(entry):
    primary = entry["ros_adapter"]
    if "resolution" in primary:
        if (set(primary) != {"kind", "port_id", "action_type", "default_endpoint", "resolution"}
                or primary["kind"] != "action" or not wire_ref(primary["resolution"])
                or any(primary[key] is not None for key in ("port_id", "action_type", "default_endpoint"))):
            raise ValueError("invalid unresolved adapter")
        return []
    if "child_ports" in primary:
        if (set(primary) != {"owner_plugin", "child_ports"} or primary["owner_plugin"] != entry["owner_plugin"]
                or not isinstance(primary["child_ports"], list) or not primary["child_ports"]):
            raise ValueError("invalid composite action owner or child ports")
        ports = primary["child_ports"]
    else:
        ports = [primary]
    ids = set()
    for port in ports:
        kind, name = port["kind"], port["port_id"]
        if kind not in {"action", "topic"} or not TOKEN.fullmatch(name) or name in ids:
            raise ValueError("invalid adapter port")
        ids.add(name)
        type_key = kind + "_type"
        interface = port[type_key]
        if (set(port) != {"kind", "port_id", type_key, "default_endpoint"}
                or not INTERFACE_TYPE.fullmatch(interface)
                or interface.split("/")[1] != {"action": "action", "topic": "msg"}[kind]
                or not topic_name(port["default_endpoint"]).startswith("/")):
            raise ValueError(f"invalid adapter interface: {name}")
    return ports


def manifest_contract(entry, manifest):
    """Return the stable hash only if owner, action, resources, schema and every port agree."""
    action = manifest.by_id(entry["action_id"])
    if (manifest.id != entry["owner_plugin"] or "action_owner" not in manifest.provides
            or action is None or "start" not in action.operations
            or set(action.resources) != set(entry["resources"])
            or canonical(action.schema) != canonical(entry["schema"])):
        raise ValueError(f"manifest contract mismatch: {entry['action_id']}")
    ports = {p["id"]: p for p in manifest.ros2_ports}
    adapters = _adapters(entry)
    if not adapters:
        raise ValueError(f"unresolved adapter: {entry['action_id']}")
    for expected in adapters:
        kind = expected["kind"]
        port = ports.get(expected["port_id"])
        if (port is None or port["direction"] != {"action": "action", "topic": "publish"}[kind]
                or port["message_types"] != [expected[kind + "_type"]]
                or port["default_topic"] != expected["default_endpoint"]
                or not port["requires_runtime_running"] or port["execution_lane"] != "control"):
            raise ValueError(f"manifest port mismatch: {entry['action_id']} {expected['port_id']}")
    return digest(canonical({"owner": manifest.id, "action": action.to_dict(),
                             "ports": [ports[a["port_id"]] for a in adapters]}))


def _text_list(value):
    return isinstance(value, list) and all(wire_ref(x) for x in value) and len(set(value)) == len(value)


def _load_action(root, entry, owners, skills, declared_resources):
    entry = dict(entry)
    action_id, owner, skill_ref = entry["action_id"], entry["owner_plugin"], entry["skill_ref"]
    if (not wire_ref(action_id) or not wire_ref(owner) or not action_id.startswith(owner + ".")
            or not wire_ref(skill_ref) or not _text_list(entry["resources"]) or not entry["resources"]
            or not _text_list(entry["preconditions"]) or type(entry["sim_supported"]) is not bool
            or entry["real_enabled_default"] is not False):
        raise ValueError(f"invalid registry action: {action_id}")
    undeclared = set(entry["resources"]) - declared_resources
    if undeclared:
        raise ValueError(f"{action_id}: undeclared resources: {', '.join(sorted(undeclared))}")
    _adapters(entry)
    schema = read_json(resource_file(root, entry["schema_ref"]))
    if (check_schema_supported(schema) or schema.get("additionalProperties") is not False
            or set(entry["units"]) != set(schema["properties"])
            or not all(isinstance(u, str) and u for u in entry["units"].values())):
        raise ValueError(f"invalid schema or units: {action_id}")
    modes = entry.get("param_modes")
    if modes is not None:
        field, alternatives = modes["field"], modes["alternatives"]
        if (set(alternatives) != set(schema["properties"][field]["enum"])
                or not set(alternatives.values()) <= set(schema["properties"])):
            raise ValueError(f"invalid parameter modes: {action_id}")
    exclusive = entry.get("one_of_fields")
    if exclusive is not None and (not _text_list(exclusive) or len(exclusive) < 2
                                  or not set(exclusive) <= set(schema["properties"])):
        raise ValueError(f"invalid exclusive fields: {action_id}")
    if skill_ref not in skills:
        skills[skill_ref] = read_text_resource(root, f"skills/{skill_ref}/SKILL.md")
    policy = read_json(resource_file(root, entry["success_policy_ref"]))
    if (policy.get("missing_evidence") != "unknown" or policy.get("group") != "A"
            or not _text_list(policy.get("required_evidence")) or not policy["required_evidence"]
            or not _text_list(policy.get("profile_refs")) or not policy["profile_refs"]):
        raise ValueError(f"invalid success policy: {action_id}")
    entry.update(schema=schema, success_policy=policy)
    manifest = owners.get(owner)
    entry["contract_hash"] = None
    entry["manifest_reason"] = "owner_manifest_missing"
    if "resolution" in entry["ros_adapter"]:
        entry["manifest_reason"] = entry["ros_adapter"]["resolution"]
    elif manifest is not None:
        try:
            entry["contract_hash"] = manifest_contract(entry, manifest)
        except ValueError:
            entry["manifest_reason"] = "registry_manifest_mismatch"
        else:
            entry["manifest_reason"] = None
    entry["manifest_verified"] = entry["contract_hash"] is not None
    return entry


@dataclass(frozen=True)
class Registry:
    _package: bytes

    @classmethod
    def load(cls, root=None, manifests=()):
        root = (Path(root) if root is not None else DEFAULT_ROOT).resolve()
        document = read_json(resource_file(root, "registry.json"))
        if document.get("schema") != "ex.action_registry.v1" or not isinstance(document.get("actions"), list):
            raise ValueError("invalid registry schema")
        resources = document.get("resources")
        if not resources or not _text_list(resources):
            raise ValueError("registry resources must be a nonempty list of unique resource IDs")
        declared_resources = set(resources)
        owners = {}
        invalid = set()
        for source in manifests:
            try:
                manifest = _manifest(source)
            except (ValueError, KeyError, TypeError, OSError):
                # A broken installed declaration must not mask other independent owners.
                if isinstance(source, Path) and source.name == "plugin.json":
                    invalid.add(source.parent.name)
                    continue
                raise
            if isinstance(source, Path) and source.name=="plugin.json" and manifest.id!=source.parent.name:
                invalid.add(source.parent.name)
                continue
            if manifest.id in owners:
                raise ValueError(f"duplicate manifest owner: {manifest.id}")
            owners[manifest.id] = manifest
        prompt = read_text_resource(root, document["prompt_ref"])
        actions, skills = {}, {}
        for declaration in document["actions"]:
            entry = _load_action(root, declaration, owners, skills, declared_resources)
            if entry["owner_plugin"] in invalid:
                entry.update(manifest_verified=False,contract_hash=None,manifest_reason="registry_manifest_mismatch")
            key = entry["action_id"]
            if key in actions:
                raise ValueError(f"duplicate registry action: {key}")
            actions[key] = entry
        if not actions:
            raise ValueError("empty registry")
        return cls(canonical({"actions": actions, "skills": skills, "prompt": prompt,
                              "registry_hash": digest(canonical(document))}))

    def freeze(self, profile=None):
        """Capture the catalog and the caller's trusted calibration/profile for this submission."""
        return FrozenCatalog.from_package(self._package, profile)
