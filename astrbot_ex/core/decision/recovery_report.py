"""Generate a qualitative planner handoff without exposing sensor data on the wire."""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
import time


SCHEMA = {"type": "object", "additionalProperties": False, "required": ["summary"],
          "properties": {"summary": {"type": "string"}}}


def evidence(service, row, report):
    """Local-only, allowlisted facts. Read optional sources even for open-loop actions."""
    sources = {source for entry in service.catalog.snapshot().entries if entry["owner"] == row.owner
               for source in entry["manifest"].get("observation_sources", {})}
    samples = []
    for frame in service.observations.snapshot(sources)[:8]:
        data = frame["data"]
        sample = {"source": frame["source_id"], "health": frame["health"]["status"],
                  "age_ms": int(frame["age_ms"])}
        if sample["health"] == "ok":
            for key in ("joint", "phase", "feedback_valid", "command_written", "stop_state",
                        "physical_stop_confirmed", "moving", "stopped", "in_motion"):
                value = data.get(key)
                if type(value) is bool or isinstance(value, str) and re.fullmatch(r"[a-zA-Z_]{1,48}", value):
                    sample[key] = value
            readings = {}
            for key, reading in data.items():
                if (isinstance(reading, dict) and reading.get("state") in ("measured", "command")
                        and type(reading.get("value")) in (int, float)
                        and re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]{0,47}", key)):
                    readings[key] = {"state": reading["state"], "value": reading["value"]}
                    if len(readings) == 8:
                        break
            if readings:
                sample["readings"] = readings
        samples.append(sample)
    result = {k:report[k] for k in ("action_id", "status", "reason_code", "retry_count",
              "stop_confirmed", "outcome", "completed_actions")}
    window = row.details.get("stop_window")
    if isinstance(window, dict):
        result["stop_window"] = {k:window[k] for k in ("sample_count", "duplicate_count", "range_raw",
            "median_drift_raw", "eligible", "reasons", "last_receipt_age_ms") if k in window}
    result["observations"] = samples
    result["runtime"] = service.actions._runtime_state
    return result


def motion_claims(value, depth=0):
    """Read only motion flags from EX-visible views, never images or arbitrary text."""
    if depth > 6:
        return []
    flags = []
    if isinstance(value, dict):
        if value.get("reason") or value.get("stale") is True:
            return []
        for name, child in list(value.items())[:32]:
            key = name.rsplit(".", 1)[-1]
            if key in ("moving", "in_motion", "stopped", "is_moving", "is_stopped") and type(child) is bool:
                flags.append({key:child})
            elif isinstance(child, (dict, list)):
                flags.extend(motion_claims(child, depth+1))
            if len(flags) >= 8:
                break
    elif isinstance(value, list):
        for item in value[:8]:
            flags.extend(motion_claims(item, depth+1))
    return flags[:8]


@dataclass
class ReportJob:
    goal: object
    epoch: int
    report: dict
    facts: dict
    terminal: tuple | None
    deadline: float
    started: bool = False
    done: bool = False
    text: str | None = None

    def generate(self, backend):
        # Executed by the existing, serialized inference worker, never by the stop loop.
        if time.monotonic() >= self.deadline:
            return None
        world = getattr(backend, "worldstate", None)
        if world is not None:
            try:
                self.facts["world_motion_claims"] = motion_claims(world.model_context())
            except Exception:
                self.facts["world_motion_claims"] = []
        system = Path(__file__).with_name("recovery_prompt.txt").read_text(encoding="utf-8")
        messages = [{"role":"system", "content":system}, {"role":"user",
            "content":json.dumps(self.facts, ensure_ascii=False, allow_nan=False)}]
        result = backend.request_step_json(messages, SCHEMA, epoch=backend.epoch,
                                           max_request_bytes=16384, check_frame=None)
        if not isinstance(result, dict) or set(result) != {"summary"} or not isinstance(result["summary"], str):
            return None
        text = " ".join(result["summary"].split()).replace("\u2019", "'").replace("\u2014", "-")
        if not 12 <= len(text) <= 420 or not re.fullmatch(r"[A-Za-z .,'!?()\-:]+", text):
            return None
        return text
