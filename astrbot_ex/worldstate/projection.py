"""Bounded field discovery and selection shared by every transport."""
from __future__ import annotations

import dataclasses
import math
import re
from array import array
from itertools import islice
from collections.abc import Mapping

NAME = re.compile(r"[A-Za-z_][\w-]{0,95}\Z")
FIELD = re.compile(r"[\w-]+(?:\[\])?(?:\.[\w-]+(?:\[\])?)*\Z")
MAX_ARRAY = 256


class TruncatedArray(list):
    """A bounded prefix of an array, reported as such by field projection."""


def normalize(value, budget=None, depth=0):
    if budget is None:
        budget = [8192]
    budget[0] -= 1
    if depth > 16 or budget[0] < 0:
        raise ValueError("sample_too_large")
    if isinstance(value, str):
        if len(value.encode()) > 8192:
            raise ValueError("field_too_large")
        return value
    if value is None or type(value) in (int, bool):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, (bytes, bytearray, memoryview)) or isinstance(value, array) and value.typecode in ("b", "B"):
        return {"bytes": len(value)}
    if dataclasses.is_dataclass(value):
        value = {field.name: getattr(value, field.name) for field in dataclasses.fields(value)}
    elif hasattr(value, "get_fields_and_field_types"):
        value = {name: getattr(value, name) for name in value.get_fields_and_field_types()}
    if isinstance(value, Mapping):
        if len(value) > MAX_ARRAY:
            raise ValueError("too_many_fields")
        return {key: normalize(item, budget, depth + 1) for key, item in value.items()
                if isinstance(key, str) and len(key) <= 128}
    # ROS uses numpy arrays for some fixed-size IDL fields.
    if type(value).__module__.split(".")[0] == "numpy" and hasattr(value, "ndim"):
        if value.ndim == 0:
            return normalize(value.item(), budget, depth)
        if value.dtype.kind in ("u", "i") and value.dtype.itemsize == 1:
            return {"bytes": value.nbytes}
    elif not isinstance(value, (tuple, list, array)):
        raise ValueError("unsupported_field_type")
    items = (normalize(item, budget, depth + 1) for item in islice(value, MAX_ARRAY))
    return TruncatedArray(items) if len(value) > MAX_ARRAY else list(items)


def paths(data, prefix=""):
    result = set()
    if isinstance(data, dict):
        for key, value in data.items():
            if not re.fullmatch(r"[\w-]+", key):
                continue
            result.update(paths(value, f"{prefix}.{key}" if prefix else key))
    elif isinstance(data, list):
        for item in data:
            result.update(paths(item, prefix + "[]"))
        if not result:
            result.add(prefix + "[]")
    elif prefix:
        result.add(prefix)
    return result


def pick(value, segments):
    if not segments:
        return value, "array_truncated" if isinstance(value, TruncatedArray) else None
    first, *tail = segments
    key = first.removesuffix("[]")
    if not isinstance(value, dict) or key not in value:
        return None, "field_missing"
    field = value[key]
    if first.endswith("[]"):
        if not isinstance(field, list):
            return None, "type_mismatch"
        items = [pick(item, tail) for item in field]
        reason = "array_truncated" if isinstance(field, TruncatedArray) else next((e for _, e in items if e), None)
        return [v for v, _ in items], reason
    return pick(field, tail)


def source_parts(key):
    if not isinstance(key, str) or len(key) > 384:
        raise ValueError("invalid_source")
    parts = key.split(":", 2)
    if len(parts) != 3 or not all(parts):
        raise ValueError("invalid_source")
    kind, owner, output = parts
    if kind == "ros":
        from astrbot_ex.core.environments.contracts import TYPE_NAME, topic_name
        if not TYPE_NAME.fullmatch(owner) or not output.startswith("/"):
            raise ValueError("invalid_ros_source")
        topic_name(output)
    elif kind == "plugin":
        if not NAME.fullmatch(output) or not NAME.fullmatch(owner):
            raise ValueError("invalid_provider")
    elif kind == "ex":
        if (output.startswith(("worldstate.views.", "worldstate.reply.")) or
                output.endswith(".worldstate.read")):
            raise ValueError("worldstate_subscription_cycle")
    else:
        raise ValueError("unknown_source_kind")
    return kind, owner, output


def parse_view_metadata(raw, owner):
    """Validate optional outputs and display labels at manifest load time."""
    if not isinstance(raw, dict):
        raise ValueError("invalid worldstate declaration")
    policies = raw.get("freshness", {})
    if not isinstance(policies, dict) or len(policies) > 128:
        raise ValueError("invalid_freshness_policy")
    for key, rule in policies.items():
        kind, publisher, _ = source_parts(key)
        if (kind not in ("ros", "ex") or kind == "ex" and publisher != owner
                or not isinstance(rule, dict) or not rule
                or rule.keys() - {"max_age_ms", "age_field", "valid_field", "epoch_field"}):
            raise ValueError("invalid_freshness_policy")
        ttl = rule.get("max_age_ms", 60000)
        if type(ttl) is not int or not 1 <= ttl <= 60000:
            raise ValueError("invalid_freshness_policy")
        for name in rule.keys() - {"max_age_ms"}:
            if not isinstance(rule[name], str) or not NAME.fullmatch(rule[name]):
                raise ValueError("invalid_freshness_policy")
        if "epoch_field" in rule and kind != "ros":
            raise ValueError("invalid_freshness_policy")
    outputs = raw.get("outputs", {})
    labels = raw.get("labels", {})
    if not isinstance(outputs, dict) or len(outputs) > 64 or not isinstance(labels, dict) or len(labels) > 256:
        raise ValueError("invalid worldstate metadata")
    for name, spec in outputs.items():
        if name in ("vision", "scan") or not NAME.fullmatch(name) or not isinstance(spec, dict):
            raise ValueError("invalid worldstate output")
        fields = spec.get("fields", [])
        if (not isinstance(spec.get("label", name), str) or not isinstance(fields, list)
                or len(fields) > 512 or any(not isinstance(f, str) or len(f) > 256 or not FIELD.fullmatch(f)
                                            for f in fields)):
            raise ValueError("invalid worldstate output fields")
    for key, label in labels.items():
        kind, target, _ = source_parts(key)
        if (kind != "ros" and target != owner) or not isinstance(label, dict):
            raise ValueError("invalid worldstate label")
    return raw
