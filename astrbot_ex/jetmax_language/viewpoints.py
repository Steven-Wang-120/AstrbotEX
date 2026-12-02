"""Resolve the approved sequence in the frozen B05 profile."""
import math

from .skills import wire_ref

CURRENT = "current"
MAX_VIEWS = 32


def viewpoint_ids(profile, sequence_ref):
    definitions = profile.get("viewpoint_sequences")
    sequence = definitions.get(sequence_ref) if isinstance(definitions, dict) and wire_ref(sequence_ref) else None
    if not isinstance(sequence, list) or not 1 <= len(sequence) < MAX_VIEWS:
        raise ValueError("invalid_viewpoint_sequence")
    ids = [item.get("viewpoint_id") if isinstance(item, dict) else item for item in sequence]
    if not all(wire_ref(name) and name != CURRENT for name in ids) or len(set(ids)) != len(ids):
        raise ValueError("invalid_viewpoint_sequence")
    return (CURRENT, *ids)


def policy_reference_valid(profile, ref, bound_params=None):
    value = profile
    for key in ref.split("."):
        value = value.get(key) if isinstance(value, dict) else None
    if ref == "search.viewpoint_sequence":
        try:
            viewpoint_ids(profile, value)
        except ValueError:
            return False
        return bound_params is None or bound_params.get("scan_viewpoints_ref") == value
    return type(value) in (int, float) and math.isfinite(value)
