"""Frozen language resources with read-only projections for the JetMax client."""
import json
import math
from dataclasses import dataclass

from astrbot_ex.core.actions.models import parse_action_manifest, validate_params

from .viewpoints import policy_reference_valid, viewpoint_ids
from .skills import canonical, digest, wire_ref


def _finite(value):
    return type(value) is int or type(value) is float and math.isfinite(value)


def _numeric_fields(schema, prefix=""):
    for field, spec in schema.get("properties", {}).items():
        name = prefix + field
        if spec.get("type") in ("integer", "number"):
            yield name, spec
        elif spec.get("type") == "object":
            yield from _numeric_fields(spec, name + ".")


def _valid_range(bounds, spec):
    if not isinstance(bounds, list) or len(bounds) != 2 or not all(_finite(n) for n in bounds):
        return False
    lo, hi = bounds
    if spec["type"] == "integer":
        lo, hi = math.ceil(lo), math.floor(hi)
    lo = max(lo, spec.get("minimum", lo))
    hi = min(hi, spec.get("maximum", hi))
    if lo > hi:
        return False
    if "exclusiveMinimum" in spec and hi <= spec["exclusiveMinimum"]:
        return False
    if "exclusiveMaximum" in spec and lo >= spec["exclusiveMaximum"]:
        return False
    return True


def _profile_blockers(entry, profile, group):
    if not profile:
        return ["profile_unavailable"]
    reasons = []
    if profile.get("sensor_origin") != "real":
        reasons.append("profile_sensor_origin_unavailable")
    if entry["owner_plugin"] == "jetmax_basic_actions" and profile.get("vision_annotations_ready") is not True:
        reasons.append("vision_annotations_pending")
    if entry["owner_plugin"] == "jetmax_basic_actions" and "fixed_wrist" in profile:
        measured = profile["fixed_wrist"]
        if not isinstance(measured, dict) or measured.get("mode") != "commissioned":
            reasons.append("fixed_wrist_observe_only")
        if isinstance(measured, dict):
            from astrbot_ex.fixed_wrist import optional_fields
            try:
                optional = optional_fields(measured)
                reasons.extend("measurement_pending:" + key for key, value in measured.items()
                               if value is None and key not in optional)
                if measured.get("mode") == "commissioned":
                    from astrbot_ex.fixed_wrist.planner import Planner
                    Planner(measured)
            except (KeyError, TypeError, ValueError) as exc:
                reasons.append("invalid_fixed_wrist:" + str(exc))
        if entry["action_id"].split(".")[1] == "search":
            reasons.append("fixed_wrist_search_unavailable")
    if entry["owner_plugin"] == "jetmax_navigation":
        if not isinstance(profile.get("chassis"),dict):
            reasons.append("chassis_calibration_missing")
        if not isinstance(profile.get("stowed_raw_windows"),dict):
            reasons.append("stow_windows_missing")
        if profile.get("load") != "unloaded":
            reasons.append("payload_travel_unverified")
    if "calibrated_workspace" in entry["preconditions"] and not profile.get("camera_to_base"):
        reasons.append("camera_extrinsics_pending")
    limits = profile.get("action_limits")
    ranges = limits.get(entry["action_id"]) if isinstance(limits, dict) else None
    ranges = ranges if isinstance(ranges, dict) else {}
    for field, spec in _numeric_fields(entry["schema"]):
        if field.startswith("destination_pose.") and profile.get("fixed_wrist", {}).get("fixture_id"):
            continue  # Only the surveyed region is accepted by the fixed-wrist executor.
        if not _valid_range(ranges.get(field), spec):
            reasons.append("profile_range_unavailable:" + field)
    guards = entry["preconditions"]
    for condition, name in (("configured_viewpoint_sequence", "viewpoint_sequences"),
                            ("configured_lift_profile", "lift_profiles")):
        if condition in guards:
            definitions = profile.get(name)
            if (not isinstance(definitions, dict) or not definitions
                    or any(not wire_ref(key) or not isinstance(value, (dict, list)) or not value
                           for key, value in definitions.items())):
                reasons.append("profile_config_unavailable:" + name)
            elif name == "viewpoint_sequences":
                try:
                    for sequence_ref in definitions:
                        viewpoint_ids(profile, sequence_ref)
                except ValueError:
                    reasons.append("profile_config_unavailable:" + name)
    if "calibrated_workspace" in guards:
        workspace = profile.get("calibrated_workspace")
        if workspace is not True and not (isinstance(workspace, dict) and workspace):
            reasons.append("workspace_uncalibrated")
    if "approved_release_angle" in guards:
        defaults = profile.get("action_defaults")
        action = defaults.get(entry["action_id"]) if isinstance(defaults, dict) else None
        angle = action.get("release_deg") if isinstance(action, dict) else None
        bounds = ranges.get("release_deg")
        spec = entry["schema"]["properties"]["release_deg"]
        if (type(angle) is not int or not _valid_range(bounds, spec)
                or not bounds[0] <= angle <= bounds[1] or not _valid_range([angle, angle], spec)):
            reasons.append("configured_release_angle_required")
    if group == "A":
        for ref in entry["success_policy"]["profile_refs"]:
            if not policy_reference_valid(profile, ref):
                reasons.append("success_policy_threshold_unavailable:" + ref)
    return reasons


def _readiness(entry, facts, capability, gate, profile_blockers):
    fields = ("configured", "type_available", "endpoint_created", "server_visible", "permitted")
    if not isinstance(facts, dict) or any(type(facts[key]) is not bool for key in fields if key in facts):
        raise ValueError("runtime port status requires booleans")
    status = {key: facts.get(key, False) for key in fields}
    status["declared"] = True
    status["manifest_verified"] = entry["manifest_verified"]
    blockers = []
    if facts.get("endpoint_created") and facts.get("contract_matches") is False:
        blockers.append("runtime_port_binding_mismatch")
    if entry["manifest_reason"]:
        blockers.append(entry["manifest_reason"])
    if capability is None:
        blockers.append("owner_runtime_unavailable")
    elif capability.get("available") is not True:
        blockers.append(capability.get("unavailable_reason") or "owner_unavailable")
    else:
        from .registry import manifest_contract
        owner = entry["owner_plugin"]
        try:
            actual = parse_action_manifest(capability["manifest"], owner=owner)
            if manifest_contract(entry, actual) != entry["contract_hash"]:
                blockers.append("runtime_manifest_mismatch")
        except (ValueError, TypeError, KeyError):
            blockers.append("runtime_manifest_mismatch")
    status["permitted"] = False
    for key in ("configured", "type_available", "endpoint_created"):
        if not status[key]:
            blockers.append(key + "_missing")
    adapter = entry["ros_adapter"]
    if adapter.get("kind") == "topic":
        blockers.append("controlled_velocity_unavailable")
        # ROS publishers have no action server. Endpoint creation is still required.
        status["server_visible"] = None
    elif not status["server_visible"]:
        blockers.append("server_not_visible")
    status["profile_ready"] = not profile_blockers
    blockers.extend(profile_blockers)
    if not gate:
        blockers.append("gate_closed")
    if facts.get("permitted") is not True:
        blockers.append("execution_not_authorized")
    status.update(permitted=not blockers, blocked_reasons=blockers)
    return status


@dataclass(frozen=True)
class FrozenCatalog:
    _data: bytes

    @classmethod
    def from_package(cls, package, profile):
        if profile is not None and not isinstance(profile, dict):
            raise ValueError("profile must be a trusted JSON object")
        content = json.loads(package)
        actions = content["actions"]
        versions = {
            "registry": content["registry_hash"], "prompt": content["prompt"]["sha256"],
            "skills": {key: value["sha256"] for key, value in content["skills"].items()},
            "schemas": {key: digest(canonical(value["schema"])) for key, value in actions.items()},
            "policies": {key: digest(canonical(value["success_policy"])) for key, value in actions.items()},
            "contracts": {key: value["contract_hash"] for key, value in actions.items()},
            "profile": digest(canonical(profile)),
        }
        # Include missing vs mismatched owner evidence, so stale catalog receipts differ.
        versions["catalog"] = digest(canonical([digest(package), versions]))
        content.update(versions=versions, profile=profile)
        return cls(canonical(content))

    @property
    def actions(self):
        return json.loads(self._data)["actions"]

    @property
    def versions(self):
        return json.loads(self._data)["versions"]

    @property
    def profile(self):
        return json.loads(self._data)["profile"]

    @property
    def catalog_version(self):
        return self.versions["catalog"]

    @property
    def prompt_version(self):
        return self.versions["prompt"]

    @property
    def prompt(self):
        return json.loads(self._data)["prompt"]["content"]

    def validate(self, action_id, params):
        entry = self.actions.get(action_id)
        if entry is None:
            raise ValueError("unsupported_action")
        errors = validate_params(entry["schema"], params)
        if errors:
            raise ValueError("; ".join(f"{err.path}: {err.message}" for err in errors))
        exclusive = entry.get("one_of_fields")
        if exclusive and len(set(params).intersection(exclusive)) != 1:
            raise ValueError("exactly one of " + ", ".join(exclusive) + " is required")
        modes = entry.get("param_modes")
        if modes:
            choices = modes["alternatives"]
            if set(params).intersection(choices.values()) != {choices[params[modes["field"]]]}:
                raise ValueError("parameters do not match the selected mode")

    def skill_get(self, skill_ref, catalog_version):
        content = json.loads(self._data)
        if catalog_version != content["versions"]["catalog"]:
            raise ValueError("version_mismatch")
        skill = content["skills"].get(skill_ref)
        if skill is None:
            raise ValueError("unknown_skill")
        return {"skill_ref": skill_ref, "catalog_version": catalog_version, **skill}

    def project(self, binding, group, *, execution_gate=False, profile_ready=False, runtime=None,
                capabilities=None, action_id_filter=None):
        """Project trusted ConnectionManager identity, EX capabilities and per-action port evidence.

        capabilities is a CapabilityCatalog.snapshot(); runtime maps action IDs to
        slot facts collected in that same deployment generation. Missing proof blocks
        execution. Neither input comes from the model or observation messages.
        """
        if (not isinstance(binding, dict) or set(binding) != {"robot_id", "route_ref", "ex_session"}
                or not all(wire_ref(value) for value in binding.values()) or group not in ("A", "C")
                or type(execution_gate) is not bool or type(profile_ready) is not bool):
            raise ValueError("invalid catalog context")
        content = json.loads(self._data)
        profile_ready = profile_ready and bool(content["profile"])
        caps = {} if capabilities is None else {c["owner"]: c for c in capabilities.entries}
        runtime = {} if runtime is None else runtime
        if not isinstance(runtime, dict):
            raise ValueError("invalid runtime proof")
        actions = []
        for action_id, entry in content["actions"].items():
            if action_id_filter is not None and action_id_filter != action_id:
                continue
            profile_blockers = (_profile_blockers(entry, content["profile"], group) if profile_ready
                                else ["profile_unavailable"])
            status = _readiness(entry, runtime.get(action_id, {}), caps.get(entry["owner_plugin"]),
                                execution_gate, profile_blockers)
            actions.append({key: value for key, value in entry.items() if key != "success_policy"} |
                           {"readiness": status})
        any_permitted = any(row["readiness"]["permitted"] for row in actions)
        return {"capability": "jetmax.control.v2", "schema_version": 2, "binding": dict(binding),
                "catalog_version": content["versions"]["catalog"], "prompt_version": content["versions"]["prompt"],
                "group": group, "execution_gate": execution_gate and any_permitted,
                "profile_ready": any(row["readiness"]["profile_ready"] and row["manifest_verified"] for row in actions),
                "prompt": content["prompt"], "actions": actions}
