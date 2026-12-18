"""The live, field-selected view of EX perception. No persisted samples."""
from __future__ import annotations

from collections import OrderedDict, deque
from concurrent.futures import wait
import copy
import hashlib
import json
import math
import threading
import time
import uuid
from dataclasses import dataclass

from astrbot_ex.core.latest import LatestWorker
from astrbot_ex.core.topic_bus import TopicMessage
from astrbot_ex.core.decision.config import atomic_json, storage_recovery_pending
from .outcomes import Outcomes
from .projection import FIELD, NAME, paths, pick, source_parts
from .sources import (RosReader, directory, freshness_policy, measurement_time, provider_result,
                      provider_sample, topic_fields, topic_jpeg)


def checked_view(raw):
    if not isinstance(raw, dict):
        raise ValueError("invalid_view")
    view_id, name = raw.get("id"), raw.get("name")
    if not isinstance(view_id, str) or not NAME.fullmatch(view_id):
        raise ValueError("invalid_view_id")
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 96:
        raise ValueError("invalid_view_name")
    audiences = raw.get("consumers", [])
    if not isinstance(audiences, list) or len(audiences) > 64:
        raise ValueError("invalid_consumers")
    for value in audiences:
        if not isinstance(value, str) or not (value in ("ex", "astrbot") or
                value.startswith("plugin:") and NAME.fullmatch(value[7:])):
            raise ValueError("invalid_consumer")
    entries = raw.get("sources")
    if not isinstance(entries, list) or not 1 <= len(entries) <= 32:
        raise ValueError("invalid_sources")
    selected = {}
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("invalid_source")
        key, fields, ttl = entry.get("key"), entry.get("fields"), entry.get("ttl_ms", 1500)
        source_parts(key)
        if (key in selected or type(ttl) is not int or not 1 <= ttl <= 60000 or
                not isinstance(fields, list) or not 1 <= len(fields) <= 64 or
                any(not isinstance(f, str) or len(f) > 256 or not FIELD.fullmatch(f) for f in fields)):
            raise ValueError("invalid_source_selection")
        selected[key] = dict(key=key, fields=list(dict.fromkeys(fields)), ttl_ms=ttl)
    return dict(id=view_id, name=name.strip(), consumers=sorted(set(audiences)), sources=list(selected.values()))


@dataclass
class Sample:
    epoch: str
    received: int
    frame: str
    data: dict
    sensor: str
    ttl: int | None
    image: bytes | None
    digest: str | None
    sampled: int
    basis: str
    provider_epoch: tuple | None = None


class ViewConflict(ValueError):
    pass


class Worldstate:
    def __init__(self, path, plugins, environment, bus):
        self.path, self.plugins, self.environment, self.bus = path, plugins, environment, bus
        self.lock = threading.RLock()
        self.poll_lock = threading.Lock()
        self.stop = threading.Event()
        self.readers = {}
        self.reader_tokens = {}
        self.read_jobs = {}
        self.lanes = {}
        self.beats = {}
        self.samples, self.errors, self.pending = {}, {}, {}
        self.provider_pending = {}
        self.cursors, self.retired = {}, {}
        self.image_offers = OrderedDict()
        self.published, self.sequence = {}, 0
        self.views, self.keys, self.revision = {}, {}, 0
        self.outcomes = Outcomes(self)
        self.reload()
        bus.view_access = self._view_access
        self.detach = bus.observe(self._message)
        self.worker = threading.Thread(target=self._run, name="worldstate", daemon=True)
        self.worker.start()

    def reload(self):
        with self.poll_lock:
            self._restore()
            for key in list(self.readers):
                self._retire_reader(key)
            for job, _ in self.read_jobs.values():
                job.cancel()
            self.read_jobs.clear()
            self.lanes.clear()

    def _restore(self):
        with self.lock:
            if storage_recovery_pending(self.path):
                raise ValueError("worldstate_storage_recovery_pending")
            raw = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {"revision": 0, "views": []}
            self.views = {v["id"]: dict(checked_view(v), revision=v["revision"]) for v in raw["views"]}
            self.revision = raw["revision"]
            self.session = uuid.uuid4().hex
            self.keys.clear()
            self.image_offers.clear()
            self.cursors.clear()
            self.retired.clear()
            self.samples.clear()
            self.pending.clear()
            self.provider_pending.clear()
            self.errors.clear()
            self.published.clear()
            self.beats.clear()
            self.bus.worldstate_heartbeat_ns = None
            self.outcomes.reset()
            self._keys()

    def _keys(self):
        wanted = {s["key"] for v in self.views.values() for s in v["sources"]}
        # Tokens fence late callbacks from an unsubscribed and re-added source.
        self.keys = {k: self.keys.get(k) or object() for k in wanted}
        for table in (self.samples, self.errors, self.pending, self.provider_pending, self.cursors, self.retired):
            for key in table.keys() - wanted:
                del table[key]

    def config(self):
        with self.lock:
            return copy.deepcopy(dict(revision=self.revision, views=list(self.views.values())))

    def change(self, revision, view=None, delete=None):
        with self.lock:
            if type(revision) is not int or revision != self.revision:
                raise ViewConflict("subscription_revision_changed")
            views = self.views.copy()
            if delete is not None:
                if delete not in views:
                    raise ValueError("unknown_view")
                deleted = views.pop(delete)
                key = delete
            else:
                value = checked_view(view)
                key = value["id"]
                if views.get(key) == dict(value, revision=views.get(key, {}).get("revision")):
                    return self.config()
                views[key] = dict(value, revision=revision + 1)
            wanted = {s["key"] for v in views.values() for s in v["sources"]}
            if len(views) > 64 or len(wanted) > 128:
                raise ValueError("subscription_capacity")
            atomic_json(self.path, {"revision": revision + 1, "views": list(views.values())})
            added = wanted - self.keys.keys()
            self.revision, self.views = revision + 1, views
            self.published.pop(key, None)
            self.beats.pop(key, None)
            for offer in list(self.image_offers):
                if offer[0] == key:
                    del self.image_offers[offer]
            self._keys()
            for source in added:
                kind, owner, topic = source_parts(source)
                if kind == "ex":
                    msg = self.bus.get_latest(topic)
                    if msg and (msg.publisher_id or msg.source) == owner:
                        self._queue(source, msg)
            data = self.config()
            self.sequence += 1
            deliver = None
            if delete:
                topic = "worldstate.views." + key
                payload = dict(view_id=key, revision=self.revision, status="deleted")
                deliver = self.bus._stage_publish(topic, TopicMessage(topic, time.time(), "worldstate", payload,
                                                                      seq=self.sequence, consumers=tuple(deleted["consumers"])))
        if deliver:
            deliver()
        return data

    def _view_access(self, owner, instance, msg):
        with self.lock:
            slot = self.plugins.registry.get(owner)
            if not slot or getattr(getattr(slot.plugin, "_astrbotex_ros", None), "owner_id", None) != instance:
                return False
            view = self.views.get(msg.payload["view_id"])
            if not view:
                return msg.payload.get("status") == "deleted"
            return (self.session == msg.payload.get("session") and view["revision"] == msg.payload["revision"]
                    and "plugin:" + owner in view["consumers"])

    def _message(self, msg):
        owner = msg.publisher_id or msg.source
        if msg.topic == f"{owner}.worldstate.read" and msg.publisher_id:
            slot = self.plugins.registry.get(owner)
            if not self._instance(slot, msg):
                return
            request = msg.payload
            req_id = request.get("request_id") if isinstance(request, dict) else None
            if not isinstance(req_id, str) or not 1 <= len(req_id) <= 128:
                return
            try:
                data = self.read(request.get("view_id"), "plugin:" + owner, request.get("fields"))
            except (ValueError, TypeError) as exc:
                data = {"error": str(exc)}
            self.bus.publish_payload("worldstate.reply." + owner, source="worldstate", timestamp=time.time(),
                                     payload=dict(request_id=req_id, result=data))
            return
        key = f"ex:{owner}:{msg.topic}"
        with self.lock:
            if key in self.keys:
                self._queue(key, msg)

    def _queue(self, key, msg):
        if msg.publisher_instance and not self._instance(self.plugins.registry.get(msg.publisher_id), msg):
            if key not in self.samples and key not in self.pending:
                self.errors[key] = "publisher_reloaded"
            return
        payload = msg.payload if isinstance(msg.payload, dict) else {}
        epoch = payload.get("source_epoch")
        if epoch is not None and (type(epoch) not in (int, str) or len(str(epoch)) > 256):
            return
        identity = (msg.publisher_instance, epoch)
        frame = payload.get("frame_id", msg.seq if msg.seq is not None else msg.receive_order)
        previous = self.cursors.get(key)
        if previous:
            prev_identity, prev_order, prev_frame = previous
            if msg.receive_order <= prev_order:
                return
            if identity == prev_identity:
                if frame == prev_frame or (type(frame) is int and type(prev_frame) is int and frame < prev_frame):
                    return
            else:
                retired = self.retired.setdefault(key, deque(maxlen=64))
                if identity in retired:
                    return
                retired.append(prev_identity)
        self.cursors[key] = identity, msg.receive_order, frame
        self.pending[key] = msg

    @staticmethod
    def _instance(slot, msg):
        return (slot and slot.enabled and slot.state == "ready" and
                getattr(getattr(slot.plugin, "_astrbotex_ros", None), "owner_id", None) == msg.publisher_instance)

    def provider_update(self, slot, value):
        # The main runtime already acquired its active vision/scan provider.
        key = f"plugin:{slot.id}:{slot.kind}"
        with self.lock:
            if key in self.keys:
                self.provider_pending[key] = (slot, value, slot.runtime_start_epoch)

    def _record(self, key, epoch, sample, sensor, ttl=None, *, sampled=None, basis="receipt"):
        epoch = json.dumps(epoch, separators=(",", ":"), ensure_ascii=False)
        previous = self.samples.get(key)
        if previous and previous.epoch != epoch:
            self.samples.pop(key)
            previous = None
        if sample is None:
            return
        data, received, frame, jpeg = sample
        if sampled is None:
            sampled = received
        policy = freshness_policy(self.plugins.registry, key)
        sampled, ttl, basis = measurement_time(policy, data, sampled, ttl, basis)
        if previous and (received < previous.received or sampled < previous.sampled or
                         str(frame) == previous.frame):
            return
        if jpeg and (len(jpeg) > 2 * 1024 * 1024 or not jpeg.startswith(b"\xff\xd8") or not jpeg.endswith(b"\xff\xd9")):
            raise ValueError("invalid_jpeg")
        self.samples[key] = Sample(epoch, received, str(frame), data, str(sensor), ttl, jpeg,
                                   hashlib.sha256(jpeg).hexdigest() if jpeg else None, sampled, basis)
        self.errors.pop(key, None)
        self.outcomes.observe(key, self.samples[key])

    def _ex(self, key, msg):
        if msg.publisher_instance and not self._instance(self.plugins.registry.get(msg.publisher_id), msg):
            raise ValueError("publisher_reloaded")
        data, encoded = topic_fields(msg.payload)
        epoch = [msg.publisher_instance or self.session, data.get("source_epoch")]
        frame = data.get("frame_id", msg.seq if msg.seq is not None else msg.receive_order)
        if msg.ttl_ms is not None and (type(msg.ttl_ms) is not int or msg.ttl_ms < 0):
            raise ValueError("invalid_source_ttl")
        if type(msg.timestamp) not in (int, float) or not math.isfinite(msg.timestamp) or msg.timestamp > time.time() + .05:
            raise ValueError("invalid_source_time")
        stamp = data.get("captured_monotonic_ns")
        if stamp is not None and (type(stamp) is not int or not 0 < stamp <= msg.received_ns):
            raise ValueError("invalid_capture_time")
        sampled = stamp or min(msg.received_ns, time.monotonic_ns() - int(max(0, time.time() - msg.timestamp) * 1e9))
        self._record(key, epoch, (data, msg.received_ns, frame, topic_jpeg(encoded)), msg.source,
                     msg.ttl_ms, sampled=sampled, basis="capture" if stamp else "publication")

    def _flush(self):
        for key, msg in self.pending.items():
            try:
                self._ex(key, msg)
            except (ValueError, TypeError, OverflowError, RecursionError) as exc:
                self.samples.pop(key, None)
                self.errors[key] = str(exc)
        self.pending.clear()

    def _retire_reader(self, key):
        # Open/read/close are serialized on the same lane, never on the clock thread.
        holder = self.readers.pop(key)
        self.reader_tokens.pop(key, None)
        self.lanes[key].submit("close", lambda: holder and holder[0].close())

    def _run(self):
        # Publish from the cache at 10 Hz. Skip missed ticks instead of replaying them.
        period = 100_000_000
        deadline = time.monotonic_ns() + period
        while not self.stop.wait(max(0, deadline - time.monotonic_ns()) / 1e9):
            try:
                self.poll(heartbeat=True)
            except Exception as exc:
                self.plugins.event_bus.emit_throttled("worldstate", str(exc), interval_sec=5, severity="warning")
            deadline += max(1, (time.monotonic_ns() - deadline) // period + 1) * period

    def _sample(self, key, kind, owner, output, reader, token):
        if kind == "ros":
            if not reader:
                reader.append(RosReader(self.environment, owner, output))
            return reader[0].read(freshness_policy(self.plugins.registry, key).get("epoch_field"))
        slot = self.plugins.registry.get(owner)
        if (output not in ("vision", "scan") and
                output not in self.plugins.view_metadata().get(owner, {}).get("outputs", {})):
            raise ValueError("undeclared_output")
        if not slot or not slot.runtime_started:
            raise ValueError("provider_unavailable")
        runtime_epoch = slot.runtime_start_epoch
        if (output in ("vision", "scan") and slot.runtime_started and
                slot is self.plugins.registry.get_slot(output)):
            with self.lock:
                if self.keys.get(key) is not token:
                    raise ValueError("publisher_reloaded")
                entry = self.provider_pending.pop(key, None)
            if not entry or entry[0] is not slot or entry[2] != runtime_epoch:
                return (slot.generation, runtime_epoch), None
            epoch, sample = provider_result(slot, entry[1])
        else:
            epoch, sample = provider_sample(slot, output)
        return [epoch[0], runtime_epoch, *epoch[1:]], sample

    def _collect(self):
        for key, (job, token) in list(self.read_jobs.items()):
            if not job.done():
                continue
            del self.read_jobs[key]
            with self.lock:
                if self.keys.get(key) is not token:
                    continue
                try:
                    epoch, sample = job.result()
                    kind, owner, output = source_parts(key)
                    if kind == "plugin":
                        slot = self.plugins.registry.get(owner)
                        if (not slot or not slot.runtime_started or
                                (slot.generation, slot.runtime_start_epoch) != tuple(epoch[:2])):
                            raise ValueError("publisher_reloaded")
                        if sample is None:
                            continue
                    self._record(key, epoch, sample, output)
                    if kind == "plugin" and key in self.samples:
                        self.samples[key].provider_epoch = (slot.generation, slot.runtime_start_epoch)
                except Exception as exc:
                    self.samples.pop(key, None)
                    self.errors[key] = str(exc)[:240] or type(exc).__name__

    def poll(self, *, heartbeat=False):
        with self.poll_lock:
            with self.lock:
                keys = self.keys.copy()
                self._flush()
            for key, token in list(self.reader_tokens.items()):
                if keys.get(key) is not token:
                    self._retire_reader(key)
                    self.lanes.pop(key, None)
            for key, (job, token) in list(self.read_jobs.items()):
                if keys.get(key) is not token:
                    job.cancel()
                    del self.read_jobs[key]
            for key in self.lanes.keys() - keys.keys():
                del self.lanes[key]
            self._collect()
            for key, token in keys.items():
                kind, owner, output = source_parts(key)
                if kind == "ex" or key in self.read_jobs:
                    continue
                try:
                    if kind == "ros" and key not in self.readers:
                        self.readers[key] = []
                        self.reader_tokens[key] = token
                    if key not in self.lanes:
                        self.lanes[key] = LatestWorker("view-source", capacity=2)
                    job = self.lanes[key].submit("read", self._sample, key, kind, owner, output,
                                                 self.readers.get(key), token)
                    self.read_jobs[key] = (job, token)
                except Exception as exc:
                    with self.lock:
                        if self.keys.get(key) is token:
                            self.samples.pop(key, None)
                            self.errors[key] = str(exc)[:240] or type(exc).__name__
            # A single bounded budget for the whole batch, never a timeout per source.
            if not heartbeat and self.read_jobs:
                wait([job for job, _ in self.read_jobs.values()], timeout=0.01)
            self._collect()
            with self.lock:
                self._flush()
                self._expire_images()
                deliveries = []
                tick = time.monotonic_ns()
                if heartbeat:
                    # Shared with provider plugins even if no views are configured.
                    self.bus.worldstate_heartbeat_ns = tick
                for view_id, view in self.views.items():
                    payload = self._project(view)
                    # The clock can return the same tick for distinct frames.
                    signature = (view["revision"], tuple(
                        (r["source_epoch"], r["frame"], r["received_monotonic_ns"], r["reason"])
                        for r in payload["sources"]
                    ))
                    if heartbeat or signature != self.published.get(view_id):
                        self.beats[view_id] = tick
                        payload.update(heartbeat_monotonic_ns=self.beats[view_id], heartbeat_age_ms=0)
                        self.published[view_id] = signature
                        self.sequence += 1
                        topic = "worldstate.views." + view_id
                        deliveries.append(self.bus._stage_publish(topic, TopicMessage(
                            topic, time.time(), "worldstate", payload, seq=self.sequence, consumers=tuple(view["consumers"]))))
        for deliver in deliveries:
            deliver()

    def _project(self, view, narrowing=None):
        now = time.monotonic_ns()
        sources = []
        allowed = {s["key"]: s["fields"] for s in view["sources"]}
        if narrowing is not None and (not isinstance(narrowing, dict) or
                any(k not in allowed or not isinstance(v, list) or not v or
                    any(f not in allowed[k] for f in v) for k, v in narrowing.items())):
            raise ValueError("field_not_selected")
        for entry in view["sources"]:
            key = entry["key"]
            if narrowing is not None and key not in narrowing:
                continue
            fields = entry["fields"] if narrowing is None else narrowing[key]
            sample = self.samples.get(key)
            reason = self.errors.get(key) or (None if sample else "no_sample")
            if sample and sample.provider_epoch is not None:
                slot = self.plugins.registry.get(key.split(":", 2)[1])
                if (not slot or not slot.runtime_started or not slot.enabled or
                        (slot.generation, slot.runtime_start_epoch) != sample.provider_epoch):
                    reason = "publisher_reloaded"
            if sample and key.startswith("ex:"):
                slot = self.plugins.registry.get(key.split(":", 2)[1])
                instance = json.loads(sample.epoch)[0]
                if instance != self.session and (not slot or not slot.enabled or
                        getattr(getattr(slot.plugin, "_astrbotex_ros", None), "owner_id", None) != instance):
                    reason = "publisher_reloaded"
            age = max(0, (now - sample.sampled) // 1000000) if sample else None
            ttl = entry["ttl_ms"]
            if sample and not reason and age > min(ttl, sample.ttl if sample.ttl is not None else 60000):
                reason = "stale"
            values, errors, ages = {}, {}, {}
            clocks = sample.data.get("field_clocks") if sample else None
            for f in fields:
                if isinstance(clocks, dict) and not reason:
                    # A compound publication may mix sensors. The longest declared
                    # field prefix wins, including for array element selectors.
                    path = f.replace("[]", "")
                    while path and path not in clocks:
                        path = path.rpartition(".")[0]
                    if path:
                        clock = clocks[path]
                        if not isinstance(clock, list) or len(clock) != 3:
                            clock = [None, None, "invalid_clock"]
                        stamp, limit, status = clock
                        ages[f] = (now - stamp) // 1_000_000 if type(stamp) is int and 0 < stamp <= now else None
                        if (status != "ok" or ages[f] is None or type(limit) is not int
                                or ages[f] > min(limit, ttl)):
                            errors[f] = "field_stale_or_missing"
                            values[f] = None
                            continue
                if reason:
                    values[f] = None
                elif f == "image":
                    values[f] = (dict(key=key, epoch=sample.epoch, frame=sample.frame, sha256=sample.digest)
                                 if sample.digest else None)
                    if not sample.digest:
                        errors[f] = "image_unavailable"
                else:
                    values[f], err = pick(sample.data, f.split("."))
                    if err:
                        errors[f] = err
            sources.append(dict(key=key, sensor=sample.sensor if sample else None, source_epoch=sample.epoch if sample else None,
                received_monotonic_ns=sample.received if sample else None, age_ms=age,
                sampled_monotonic_ns=sample.sampled if sample else None,
                age_basis=sample.basis if sample else None,
                frame=sample.frame if sample else None, reason=reason, values=values, field_errors=errors, field_age_ms=ages))
        beat = self.beats.get(view["id"])
        result = dict(view_id=view["id"], revision=view["revision"], session=self.session, sources=sources,
                      heartbeat_monotonic_ns=beat, heartbeat_age_ms=(now - beat) // 1_000_000 if beat else None)
        if len(json.dumps(result, ensure_ascii=False).encode()) > 128 * 1024:
            for row in sources:
                row.update(values=dict.fromkeys(row["values"]), reason="view_too_large")
        return result

    def read(self, view_id, consumer=None, fields=None):
        with self.lock:
            self._flush()
            view = self.views.get(view_id)
            if not view or consumer is not None and consumer not in view["consumers"]:
                raise ValueError("view_unavailable")
            result = self._project(view, fields)
            if consumer in (None, "ex", "astrbot"):
                self._offer_images(view, consumer, result)
            return copy.deepcopy(result)

    def assigned(self, consumer):
        with self.lock:
            return [{"id": v["id"], "name": v["name"], "topic": "worldstate.views." + v["id"]}
                    for v in self.views.values() if consumer in v["consumers"]]

    def model_context(self):
        with self.lock:
            self._flush()
            return [self.read(v["id"], "ex") for v in self.views.values() if "ex" in v["consumers"]]

    def current(self, readings):
        with self.lock:
            for old in readings:
                try:
                    view = self.views.get(old["view_id"])
                    if not view or "ex" not in view["consumers"]:
                        return False
                    self._flush()
                    new = self._project(view)
                except ValueError:
                    return False
                if (new["session"], new["revision"]) != (old["session"], old["revision"]):
                    return False
                for left, right in zip(old["sources"], new["sources"]):
                    if (left["source_epoch"] != right["source_epoch"] or (not left["reason"] and right["reason"])
                            or right["field_errors"].keys() - left.get("field_errors", {}).keys()):
                        return False
            return True

    def _expire_images(self):
        now = time.monotonic_ns()
        for key, (_, expires) in list(self.image_offers.items()):
            if expires < now:
                del self.image_offers[key]

    def _offer_images(self, view, consumer, result):
        # Hold only frames explicitly offered to a model, until the source TTL
        # or eviction. A rolling camera otherwise loses every frame during inference.
        self._expire_images()
        selections = {s["key"]: s for s in view["sources"]}
        for row in result["sources"]:
            ref = row["values"].get("image")
            if not ref:
                continue
            sample = self.samples[row["key"]]
            ttl = selections[row["key"]]["ttl_ms"]
            if sample.ttl is not None:
                ttl = min(ttl, sample.ttl)
            key = (view["id"], consumer, ref["key"], ref["epoch"], ref["frame"], ref["sha256"])
            self.image_offers[key] = sample.image, sample.sampled + ttl * 1_000_000
            self.image_offers.move_to_end(key)
        while len(self.image_offers) > 32:
            self.image_offers.popitem(last=False)

    def image(self, view_id, consumer, ref):
        if not isinstance(ref, dict) or not isinstance(ref.get("key"), str):
            raise ValueError("invalid_image_ref")
        key = ref["key"]
        with self.lock:
            self._flush()
            view = self.views.get(view_id)
            if not view or (consumer is not None and consumer not in view["consumers"]):
                raise ValueError("view_unavailable")
            row = self._project(view, {key: ["image"]})["sources"][0]
            if row["reason"]:
                raise ValueError(row["reason"])
            if row["values"]["image"] == ref:
                return self.samples[key].image
            if (set(ref) == {"key", "epoch", "frame", "sha256"} and
                    all(isinstance(v, str) for v in ref.values()) and row["source_epoch"] == ref["epoch"]):
                offer = self.image_offers.get((view_id, consumer, key, ref["epoch"], ref["frame"], ref["sha256"]))
                if offer and time.monotonic_ns() <= offer[1]:
                    return offer[0]
            raise ValueError("frame_unavailable")

    def publishers(self):
        rows = self.plugins.list_publishers()
        with self.lock:
            if not self.views:
                return rows
        row = next((r for r in rows if r["plugin_id"] == "worldstate"), None)
        if row is None:
            row = dict(plugin_id="worldstate", name="Worldstate", category="perception", topics=[])
            rows.append(row)
        with self.lock:
            for view in self.views.values():
                row["topics"].append(dict(topic="worldstate.views." + view["id"], label=view["name"],
                                          schema="worldstate.view.v1", enabled=True))
            if self.views:
                row.update(enabled=True, publish_enabled=True)
        return rows

    def catalog(self):
        rows = directory(self.plugins, self.environment, self.bus)
        with self.lock:
            for key in self.keys:
                rows.setdefault(key, {"label": key.split(":", 2)[2]})
            for key, sample in self.samples.items():
                row = rows.setdefault(key, {})
                row["fields"] = sorted(set(row.get("fields", [])) | paths(sample.data) | ({"image"} if sample.image else set()))[:512]
        return [dict(key=key, **value) for key, value in sorted(rows.items())]

    def close(self):
        self.detach()
        if self.bus.view_access == self._view_access:
            self.bus.view_access = None
        self.stop.set()
        self.worker.join()
        self.bus.worldstate_heartbeat_ns = None
        with self.poll_lock:
            for key in list(self.readers):
                self._retire_reader(key)
            for job, _ in self.read_jobs.values():
                job.cancel()
            self.read_jobs.clear()
            self.lanes.clear()
