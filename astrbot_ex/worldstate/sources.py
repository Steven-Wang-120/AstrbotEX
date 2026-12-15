"""ROS and provider readers. Only selected sources acquire a reader."""
from __future__ import annotations

import base64
import binascii
import dataclasses
import typing
import json
import time
from astrbot_ex.core.models import ScanResult, VisionResult

from astrbot_ex.core.environments.plugin_api import PluginRosFacade
from astrbot_ex.core.environments.ros2.interfaces import load_message
from .projection import normalize, paths, source_parts


def topic_fields(payload):
    if not isinstance(payload, dict):
        raise ValueError("expected_object")
    # The embedded YOLO raw_packet contains a JPEG next to its detection fields.
    # Keep the encoded bytes out of field discovery and model summaries.
    encoded = payload.get("jpeg_base64")
    if "jpeg_base64" in payload:
        payload = {k: v for k, v in payload.items() if k != "jpeg_base64"}
    return normalize(payload), encoded


def topic_jpeg(encoded):
    if not isinstance(encoded, str) or len(encoded) > 4 * ((2 * 1024 * 1024 + 2) // 3):
        return None
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        return None
    return raw if len(raw) <= 2 * 1024 * 1024 and raw.startswith(b"\xff\xd8") and raw.endswith(b"\xff\xd9") else None


def directory(plugins, environment, bus):
    sources = {}
    for publisher in plugins.list_publishers():
        for item in publisher["topics"]:
            topic = item["topic"]
            if topic.endswith(".worldstate.read") or topic.startswith(("worldstate.views.", "worldstate.reply.")):
                continue
            key = f'ex:{publisher["plugin_id"]}:{topic}'
            sources[key] = dict(label=item.get("label") or topic, schema=item.get("schema"),
                                fields=item.get("fields", []), enabled=publisher["enabled"] and publisher["publish_enabled"] and item["enabled"])
    for topic in bus.list_topics():
        msg = bus.get_latest(topic)
        if msg and not topic.startswith(("worldstate.views.", "worldstate.reply.")) and not topic.endswith(".worldstate.read"):
            owner = msg.publisher_id or msg.source
            key = f"ex:{owner}:{topic}"
            row = sources.setdefault(key, {"label": topic})
            try:
                data, encoded = topic_fields(msg.payload)
                fields = paths(data)
                if encoded is not None:
                    fields.add("image")
                row["fields"] = sorted(set(row.get("fields", ())) | fields)[:512]
            except (TypeError, ValueError):
                pass
    for slot in plugins.registry.list():
        if slot.kind in ("vision", "scan"):
            sources[f"plugin:{slot.id}:{slot.kind}"] = dict(label=slot.name, enabled=slot.enabled,
                fields=provider_fields(VisionResult if slot.kind == "vision" else ScanResult))
    for owner, metadata in plugins.view_metadata().items():
        slot = plugins.registry.get(owner)
        for output, spec in metadata.get("outputs", {}).items():
            sources[f"plugin:{owner}:{output}"] = dict(
                label=spec.get("label", output), fields=spec.get("fields", []),
                enabled=bool(slot and slot.enabled))
    for topic in environment.graph().get("topics", []):
        for typ in topic["types"]:
            key = f'ros:{typ}:{topic["name"]}'
            try:
                source_parts(key)
            except ValueError:
                continue
            row = dict(label=topic["name"], message_type=typ, publishers=topic.get("publishers", []))
            sources[key] = row
    return sources


def provider_fields(cls, prefix=""):
    result = []
    for name, field_type in typing.get_type_hints(cls).items():
        field = prefix + name
        if typing.get_origin(field_type) is list:
            field += "[]"
            field_type = typing.get_args(field_type)[0]
        if dataclasses.is_dataclass(field_type):
            result.extend(provider_fields(field_type, field + "."))
        else:
            result.append(field)
    return result


def declared_ros_fields(typ):
    # Walk the ROS IDL, including the element type of empty message sequences.
    from rosidl_parser.definition import AbstractNestedType, NamespacedType
    result = []
    def walk(cls, prefix, depth):
        if depth > 12 or len(result) >= 512:
            return
        for name, slot_type in zip(cls.get_fields_and_field_types(), cls.SLOT_TYPES):
            path = prefix + name
            if isinstance(slot_type, AbstractNestedType):
                path += "[]"
                slot_type = slot_type.value_type
            if isinstance(slot_type, NamespacedType):
                walk(load_message("/".join(slot_type.namespaced_name())), path + ".", depth + 1)
            else:
                result.append(path)
    walk(load_message(typ), "", 0)
    if typ == "sensor_msgs/msg/CompressedImage":
        result.append("image")
    return result


class RosReader:
    def __init__(self, environment, typ, topic):
        self.environment, self.typ, self.topic = environment, typ, topic
        self.facade = self.port = None
        self.handle = None
        self.last_gid = None
        self.last_binding = None
        self.last_stamp = None

    def bind(self):
        env = self.environment
        with env.resources_lock:
            existing = next((p for owner in list(env._owners.values()) if owner.plugin_id != "worldstate_inputs"
                             for p in owner.ports() if p.declaration["direction"] == "subscribe"
                             and p.binding["enabled"] and p.binding["message_type"] == self.typ
                             and (p.resolved_topic or p.binding["topic"]) == self.topic and not p.closed), None)
            if existing is self.port and (existing or self.facade and not self.facade.closed):
                return
            self.close()
            if existing:
                self.port = existing
                with existing.lock:
                    existing.mirrors += 1
            else:
                port = dict(id="input", direction="subscribe", message_types=[self.typ], default_topic=self.topic)
                self.facade = PluginRosFacade(plugin_id="worldstate_inputs", environment_manager=env, ports=[port])
                self.handle = self.facade.subscribe("input")

    def read(self):
        self.bind()
        if self.port:
            with self.port.lock:
                item = self.port.mirrored_sample
                status = self.port.status()
        else:
            item, status = self.handle.take_latest(), self.handle.status()
        if not status["resource_created"] or status["state"] in ("error", "qos_mismatch", "qos_incompatible"):
            raise ValueError(status.get("reason_code") or status["state"])
        epoch = [status["owner_generation"], status["environment_generation"], status["binding_generation"]]
        if epoch != self.last_binding:
            self.last_binding = epoch
            self.last_gid = self.last_stamp = None
        if item and item.source_id in ("ambiguous_publisher", "publisher_unknown"):
            raise ValueError(item.source_id)
        if item and item.source_id != self.last_gid:
            self.last_gid, self.last_stamp = item.source_id, None
        epoch = [*epoch, self.last_gid]
        if item is None:
            return epoch, None
        raw = item.message
        stamp = getattr(getattr(raw, "header", None), "stamp", None)
        stamped = stamp and (stamp.sec or stamp.nanosec)
        if stamped:
            stamp_id = (stamp.sec, stamp.nanosec)
            if self.last_stamp is not None and stamp_id <= self.last_stamp:
                return epoch, None
            self.last_stamp = stamp_id
        jpeg = None
        if self.typ == "sensor_msgs/msg/CompressedImage" and "jpeg" in raw.format.lower():
            if len(raw.data) > 2 * 1024 * 1024:
                raise ValueError("image_too_large")
            jpeg = bytes(raw.data)
        data = normalize(raw)
        if self.typ == "std_msgs/msg/String" and raw.data.lstrip().startswith(("{", "[")):
            try:
                data["json"] = normalize(json.loads(raw.data))
            except (ValueError, RecursionError):
                pass
        frame = f"{stamp.sec}.{stamp.nanosec:09d}" if stamped else str(item.received_monotonic_ns)
        return epoch, (data, item.received_monotonic_ns, frame, jpeg)

    def close(self):
        if self.port:
            with self.port.lock:
                self.port.mirrors -= 1
                if not self.port.mirrors:
                    self.port.mirrored_sample = None
            self.port = None
        if self.facade:
            self.facade.close()
            self.facade = self.handle = None


def provider_sample(slot, output):
    if not slot or not slot.enabled or slot.state != "ready" or not slot.runtime_started:
        raise ValueError("provider_unavailable")
    if output not in ("vision", "scan"):
        if not slot.has_method("read_view_source"):
            raise ValueError("provider_unavailable")
        sample = slot.call("read_view_source", output, timeout=0.15)
        received = sample["received_ns"]
        if type(received) is not int or not 0 < received <= time.monotonic_ns():
            raise ValueError("invalid_source_time")
        return [slot.generation, sample["source_epoch"]], (
            normalize(sample["data"]), received, sample["frame"], sample.get("image"))
    if slot.kind != output:
        raise ValueError("provider_type_changed")
    value = slot.call("get_result" if output == "vision" else "get_scan", timeout=0.15)
    return provider_result(slot, value)


def provider_result(slot, value):
    if value is None:
        raise ValueError("provider_no_sample")
    # A cached provider result must retain its age across repeated reads.
    received = time.monotonic_ns() - int(max(0, time.time() - value.timestamp) * 1e9)
    return [slot.generation], (normalize(value), received, value.frame_id, None)
