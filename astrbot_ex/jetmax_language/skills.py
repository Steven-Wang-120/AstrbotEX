"""Read versioned UTF-8 resources within one registry package."""
import hashlib
import json
import re
from pathlib import Path


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def digest(value):
    return hashlib.sha256(value).hexdigest()


def wire_ref(value):
    return (isinstance(value, str) and 0 < len(value) <= 128 and value.strip() == value
            and not re.search(r"[/\\\x00-\x1f\x7f]", value))


def resource_file(root, relative):
    if not isinstance(relative, str) or Path(relative).is_absolute():
        raise ValueError(f"invalid resource reference: {relative!r}")
    path = (root / relative).resolve()
    if not path.is_relative_to(root):
        raise ValueError(f"resource escapes package: {relative}")
    return path


def read_json(path):
    def unique_fields(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"{path}: duplicate field {key}")
            result[key] = value
        return result

    def reject_constant(value):
        raise ValueError(f"{path}: invalid number {value}")

    return json.loads(path.read_bytes(), object_pairs_hook=unique_fields, parse_constant=reject_constant)


def read_text_resource(root, relative):
    raw = resource_file(root, relative).read_bytes()
    content = raw.decode("utf-8")
    if not content.strip():
        raise ValueError(f"empty text resource: {relative}")
    sha = digest(raw)
    return {"content": content, "version": sha, "sha256": sha}
