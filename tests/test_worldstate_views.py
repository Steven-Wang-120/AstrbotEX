import concurrent.futures
import hashlib
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from astrbot_ex.core.event_bus import EventBus
from astrbot_ex.core.environments.manager import EnvironmentManager
from astrbot_ex.core.local_plugins import LocalPluginManager
from astrbot_ex.core.plugin_registry import PluginRegistry
from astrbot_ex.core.topic_bus import TopicBus, TopicMessage
from astrbot_ex.worldstate.api import upper_read
from astrbot_ex.worldstate.service import Worldstate, ViewConflict
from astrbot_ex.core.step_input import TrustedControlContext


def source(key, *fields, ttl=1500):
    return dict(key=key, fields=list(fields), ttl_ms=ttl)


class ViewsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.bus, events, self.registry = TopicBus(), EventBus(), PluginRegistry()
        self.env = EnvironmentManager(data_root=self.root, event_bus=events, topic_bus=self.bus)
        self.plugins = LocalPluginManager(plugins_root=self.root/"plugins", state_path=self.root/"enabled.json",
            registry=self.registry, event_bus=events, topic_bus=self.bus, environment_manager=self.env)
        for owner in ("left", "right"):
            folder = self.root/"plugins/perception"/owner
            folder.mkdir(parents=True)
            (folder/"plugin.json").write_text(json.dumps(dict(id=owner, name=owner, entry="main.py", version="1",
                provides=["telemetry_provider"], publishes=[dict(topic=owner+".detections", fields=["objects[].score"])])))
            (folder/"main.py").write_text("class Plugin: pass")
        self.plugins.discover()
        for owner in ("left", "right"):
            self.plugins.set_enabled(owner, True)
            self.addCleanup(self.registry.unregister, owner)
        self.path = self.root/"profiles/default/worldstate_views.json"
        self.ws = Worldstate(self.path, self.plugins, self.env, self.bus)
        self.addCleanup(lambda: self.ws.close())
        self.left = "ex:left:left.detections"
        self.right = "ex:right:right.detections"

    def configure(self, name, *sources, audiences=("ex","astrbot","plugin:left")):
        self.ws.change(self.ws.revision, dict(id=name, name=name, consumers=list(audiences), sources=list(sources)))

    def publish(self, owner, seq, score):
        slot = self.registry.get(owner)
        slot.plugin._astrbotex_context.topic_bus.publish_payload(owner+".detections",
            timestamp=time.time(), source="same_camera", seq=seq, payload={"objects":[{"score":score,"label":owner}]})

    def test_independent_views_source_identity_updates_and_narrowing(self):
        self.configure("scores",source(self.left,"objects[].score"),source(self.right,"objects[].score"))
        self.configure("labels",source(self.left,"objects[].label"),audiences=("plugin:right",))
        self.publish("left",7,0.4)
        self.publish("right",7,0.91)
        self.ws.poll()
        result = self.bus.get_latest("worldstate.views.scores").payload
        self.assertEqual([s["values"] for s in result["sources"]],[{"objects[].score":[0.4]},{"objects[].score":[0.91]}])
        self.assertEqual({s["sensor"] for s in result["sources"]},{"same_camera"})
        with self.assertRaisesRegex(ValueError,"unavailable"):
            self.ws.read("labels","astrbot")
        with self.assertRaisesRegex(ValueError,"not_selected"):
            self.ws.read("scores","ex",{self.left:["objects[].label"]})
        self.assertEqual(len(self.ws.read("scores","ex",{self.right:["objects[].score"]})["sources"]),1)
        self.assertIn("objects[].score",next(r for r in self.ws.catalog() if r["key"]==self.left)["fields"])
        self.assertEqual(self.ws.assigned("ex")[0]["id"],"scores")

    def test_cas_persistence_and_delete_tombstone(self):
        self.configure("v",source(self.left,"objects[].score"))
        self.configure("other",source(self.right,"objects[].label"))
        self.publish("left",1,0.5)
        with self.assertRaises(ViewConflict):
            self.ws.change(0,delete="other")
        with patch("astrbot_ex.worldstate.service.atomic_json",side_effect=OSError("full")):
            with self.assertRaises(OSError):
                self.ws.change(2,delete="other")
        self.ws.close()
        self.ws = Worldstate(self.path,self.plugins,self.env,self.bus)
        self.assertEqual([v["revision"] for v in self.ws.config()["views"]],[1,2])
        self.assertIsNone(self.ws.read("v")["sources"][0]["values"]["objects[].score"])
        self.ws.change(2,delete="v")
        self.assertEqual(self.bus.get_latest("worldstate.views.v").payload["status"],"deleted")
        self.assertEqual(self.ws.config()["views"][0]["revision"],2)

    def test_duplicates_stale_fields_and_reload(self):
        self.configure("v",source(self.left,"objects[].score","not_here",ttl=20))
        self.publish("left",3,0.5)
        before=self.ws.read("v")["sources"][0]
        self.assertEqual(before["field_errors"],{"not_here":"field_missing"})
        self.publish("left",2,0.8)
        self.assertEqual(self.ws.read("v")["sources"][0]["received_monotonic_ns"],before["received_monotonic_ns"])
        time.sleep(.03)
        self.assertEqual(self.ws.read("v")["sources"][0]["reason"],"stale")
        old = self.registry.get("left").plugin._astrbotex_context
        self.plugins.update_config("left",{"note":"reload"})
        old.topic_bus.publish_payload("left.detections",timestamp=time.time(),source="same_camera",seq=4,payload={})
        self.assertEqual(self.ws.read("v")["sources"][0]["reason"],"publisher_reloaded")
        self.publish("left",1,1)
        self.assertNotEqual(self.ws.read("v")["sources"][0]["source_epoch"],before["source_epoch"])

    def test_correlated_topic_queries_and_cycle(self):
        self.configure("v",source(self.left,"objects[].score"))
        self.publish("left",1,0.5)
        with self.assertRaisesRegex(ValueError,"cycle"):
            self.configure("bad",source("ex:worldstate:worldstate.views.v","age_ms"))
        inbox = self.bus.subscribe_inbox("worldstate.reply.left",max_messages=16)
        self.addCleanup(inbox.close)
        def query(i):
            self.registry.get("left").plugin._astrbotex_context.topic_bus.publish_payload("left.worldstate.read",
                source="camera",timestamp=time.time(),payload=dict(view_id="v",request_id=str(i)))
        with concurrent.futures.ThreadPoolExecutor(4) as runner:
            list(runner.map(query,range(12)))
        replies=[inbox.get(timeout=1).payload for _ in range(12)]
        self.assertEqual({r["request_id"] for r in replies},{str(i) for i in range(12)})
        self.assertTrue(all(r["result"]["sources"][0]["values"]=={"objects[].score":[0.5]} for r in replies))

    def test_trusted_upper_route_and_exact_image(self):
        key="plugin:left:front"
        self.configure("camera",source(key,"image"))
        # Hold the store while driving deterministic samples independent of the poller.
        with self.ws.lock:
            def record(i):
                raw=b"\xff\xd8"+bytes([i])*180000+b"\xff\xd9"
                self.ws._record(key,["camera",1],({},time.monotonic_ns(),i,raw),"front")
                return raw
            raw=record(1)
            ref=self.ws.read("camera","ex")["sources"][0]["values"]["image"]
            self.assertEqual(ref["sha256"],hashlib.sha256(raw).hexdigest())
            identity=TrustedControlContext("r",("route",),"s")
            body=dict(op="image",view_id="camera",ref=ref,ex_session="s",robot_id="r",route_ref="route",conversation="chat")
            ok,first=upper_read(self.ws,identity,body,None)
            self.assertTrue(ok["ok"])
            self.assertEqual(first+upper_read(self.ws,identity,dict(body,offset=len(first)),None)[1],raw)
            self.assertFalse(upper_read(self.ws,identity,dict(body,ex_session="old"),None)[0]["ok"])
            record(2)
            self.assertEqual(upper_read(self.ws,identity,body,None)[0]["error"],"frame_unavailable")

    def test_no_machine_specific_sources_installed(self):
        self.assertEqual(set(self.plugins.records), {"left", "right"})
        self.assertFalse(any(item["key"].startswith("plugin:") for item in self.ws.catalog()))
        self.assertFalse((self.root / "plugins/perception/worldstate").exists())

    def test_equal_timestamps_do_not_lose_updates(self):
        self.configure("scores", source(self.left, "objects[].score"))
        with patch("astrbot_ex.core.topic_bus.monotonic_ns", return_value=time.monotonic_ns()):
            self.publish("left", 1, 0.1)
            self.publish("left", 2, 0.2)
        self.assertEqual(self.ws.read("scores")["sources"][0]["values"]["objects[].score"], [0.2])

    def test_equal_timestamp_frames_reach_subscribers_without_duplicate_delivery(self):
        self.configure("scores", source(self.left, "objects[].score"))
        ctx = self.registry.get("left").plugin._astrbotex_context
        inbox = ctx.subscribe("worldstate.views.scores", max_messages=4)
        self.addCleanup(inbox.close)
        # Drive both polling cycles explicitly so a background poll cannot coalesce them.
        self.ws.stop.set()
        self.ws.worker.join()
        inbox.take_latest()
        stamp = time.monotonic_ns()
        with (patch("astrbot_ex.core.topic_bus.monotonic_ns", return_value=stamp),
              patch("astrbot_ex.worldstate.service.time.monotonic_ns", return_value=stamp),
              patch("astrbot_ex.worldstate.service.time.time", return_value=2000.0)):
            for frame in (1, 2):
                self.publish("left", frame, frame / 10)
                self.ws.poll()
                update = inbox.take_latest()
                self.assertIsNotNone(update)
                row = update.payload["sources"][0]
                self.assertEqual(row["frame"], str(frame))
                self.assertEqual(row["values"]["objects[].score"], [frame / 10])
                self.assertEqual(row["received_monotonic_ns"], stamp)
                self.ws.poll()
                self.assertIsNone(inbox.take_latest())

    def test_heartbeat_survives_slow_source_and_expires_unchanged_feedback(self):
        import threading
        gate = threading.Event()
        entered = threading.Event()
        def slow(*args):
            entered.set()
            gate.wait(2)
            raise ValueError("late_source")
        self.configure("independent", source("plugin:left:vision","frame_id"),
                       source(self.right, "objects[].score", ttl=40))
        with patch.object(self.ws, "_sample", side_effect=slow):
            try:
                self.publish("right", 1, .5)
                self.ws.poll(heartbeat=True)
                self.assertTrue(entered.wait(1))
                topic = "worldstate.views.independent"
                first = self.bus.get_latest(topic)
                self.assertEqual(first.payload["sources"][1]["values"]["objects[].score"], [.5])
                limit = time.monotonic() + .8
                while time.monotonic() < limit:
                    last = self.bus.get_latest(topic)
                    if last.seq >= first.seq + 2:
                        break
                    time.sleep(.005)
                self.assertGreaterEqual(last.seq, first.seq + 2)
                self.assertEqual(last.payload["sources"][1]["reason"], "stale")
                self.assertEqual(first.payload["sources"][1]["received_monotonic_ns"],
                                 last.payload["sources"][1]["received_monotonic_ns"])
            finally:
                gate.set()

    def test_device_declares_its_own_clock_and_validity_fields(self):
        from astrbot_ex.worldstate.projection import parse_view_metadata
        slot = self.registry.get("left")
        rule = {"max_age_ms": 200, "age_field": "lag_ms", "valid_field": "valid"}
        slot.metadata["worldstate"] = parse_view_metadata({"freshness": {self.left: rule}}, "left")
        self.configure("sensors", source(self.left, "value"), source(self.right, "value"))
        def emit(owner, n, **fields):
            self.registry.get(owner).plugin._astrbotex_context.topic_bus.publish_payload(
                owner + ".detections", source=owner, timestamp=time.time(), seq=n, payload=dict(value=n, **fields))
        emit("left", 1, valid=True, lag_ms=350)
        emit("right", 1, valid=False, lag_ms=350)
        old, regular = self.ws.read("sensors")["sources"]
        self.assertEqual(old["reason"], "stale")
        self.assertGreaterEqual(old["age_ms"], 350)
        self.assertEqual(old["age_basis"], "measurement_estimate")
        self.assertIsNone(regular["reason"])
        emit("left", 2, valid=False)
        self.assertEqual(self.ws.read("sensors")["sources"][0]["reason"], "feedback_invalid")
        emit("left", 3, valid=True, lag_ms=1)
        self.assertEqual(self.ws.read("sensors")["sources"][0]["values"]["value"], 3)
        with self.assertRaises(ValueError):
            parse_view_metadata({"freshness": {self.right: rule}}, "left")

    def test_heartbeat_read_never_renews_repeated_sensor_frame(self):
        self.ws.stop.set()
        self.ws.worker.join()
        key = "ex:sensor:sensor.packet"
        self.configure("age", source(key, "value", ttl=50))
        def frame(seq):
            self.bus.publish_payload("sensor.packet", source="sensor", seq=seq, timestamp=time.time(),
                                     payload=dict(frame_id=3, value=seq, source_epoch="a"))
        frame(1)
        self.assertIsNone(self.ws.read("age")["heartbeat_age_ms"])
        self.ws.poll(heartbeat=True)
        before = self.ws.read("age")
        time.sleep(.065)
        frame(2)
        self.assertGreaterEqual(self.ws.read("age")["heartbeat_age_ms"], 50)
        self.ws.poll(heartbeat=True)
        after = self.ws.read("age")
        self.assertLess(after["heartbeat_age_ms"], after["sources"][0]["age_ms"])
        self.assertEqual(before["sources"][0]["received_monotonic_ns"], after["sources"][0]["received_monotonic_ns"])
        self.assertEqual(after["sources"][0]["reason"], "stale")

    def test_stalled_subscriber_and_five_stalled_readers_do_not_starve_sixth(self):
        import threading
        gate, fast, slow = threading.Event(), threading.Event(), threading.Event()
        self.addCleanup(gate.set)
        def stuck(message):
            slow.set()
            gate.wait(3)
        def sample(key, *args):
            if key.endswith("fast"):
                return [1], ({"data": "live"}, time.monotonic_ns(), 1, None)
            gate.wait(3)
            return [1], None
        topic = "worldstate.views.six"
        self.addCleanup(self.bus.subscribe(topic, stuck))
        self.addCleanup(self.bus.subscribe(topic, lambda msg: fast.set() if
            msg.payload["sources"][-1]["values"]["data"] == "live" else None))
        with patch.object(self.ws, "_sample", side_effect=sample):
            keys = ["ros:std_msgs/msg/String:/s" + str(i) for i in range(5)] + ["ros:std_msgs/msg/String:/fast"]
            self.configure("six", *(source(k, "data") for k in keys))
            self.assertTrue(slow.wait(1))
            self.assertTrue(fast.wait(1))
            started = time.monotonic()
            self.ws.close()
            self.assertLess(time.monotonic() - started, .5)

    def test_committed_action_exact_post_frame_reaches_model_and_obeys_scope(self):
        import base64
        from tests.test_action_ledger import BINDING, command, ActionLedger, ActionStatus
        from astrbot_ex.core.decision.backends.openai_json import OpenAIJsonBackend
        from astrbot_ex.worldstate.outcomes import binding_scope
        ledger = ActionLedger(self.root / "outcome.db")
        self.addCleanup(ledger.close)
        outcomes = self.ws.outcomes
        outcomes.ledger = ledger
        key = "ex:cam:cam.marked"
        self.configure("marked", source(key, "image"))
        def frame(i, stamp):
            raw = b"\xff\xd8" + bytes([i]) + b"\xff\xd9"
            self.bus.publish_payload("cam.marked", timestamp=time.time(), source="cam", seq=i,
                payload=dict(frame_id=i, source_epoch="boot", annotated=True, captured_monotonic_ns=stamp,
                             jpeg_base64=base64.b64encode(raw).decode()))
            self.ws.read("marked")
            return raw
        scope = ("session", "task", {("goal", 1)})
        old = time.monotonic_ns()
        ledger.admit(command("one"), ["arm"], BINDING, task_id="task").result()
        ledger.report("one", BINDING, ActionStatus.ACCEPTED).result()
        ledger.report("one", BINDING, ActionStatus.RUNNING).result()
        self.assertFalse(outcomes.read(*scope))
        end = ledger.report("one", BINDING, ActionStatus.SUCCEEDED,
                            details={"message": "completed", "private": "omit"}).result()
        frame(1, old)
        self.assertEqual(outcomes.read(*scope)[0]["post_action"]["state"], "pending")
        # Windows monotonic clock ticks may be coarser than the action and frame
        # operations. Ensure the test frame starts strictly after the commit.
        commit_ns = ledger.recent_terminals()[-1][0]
        deadline = time.perf_counter() + 1
        while time.monotonic_ns() <= commit_ns and time.perf_counter() < deadline:
            time.sleep(.001)
        stamp = time.monotonic_ns()
        self.assertGreater(stamp, commit_ns)
        raw = frame(2, stamp)
        frame(3, time.monotonic_ns())
        self.assertFalse(outcomes.read("other", *scope[1:]))
        self.assertFalse(outcomes.read("session", "other", scope[2]))
        self.assertFalse(outcomes.read("session", "task", {("goal", 2)}))
        backend = OpenAIJsonBackend()
        backend.worldstate = self.ws
        def exchange(messages, *args):
            if len(messages) == 2:
                entry = json.loads(messages[1]["content"])["action_results"][0]
                self.assertEqual(entry["message"], "completed")
                self.assertNotIn("private", str(entry))
                self.assertEqual(entry["terminal_snapshot_id"], end.details["terminal_snapshot_id"])
                self.assertEqual(entry["post_action"]["ref"]["frame"], "2")
                return {"read_images": [dict(view_id="marked", ref=entry["post_action"]["ref"])]}
            url = messages[-1]["content"][-1]["image_url"]["url"]
            self.assertEqual(base64.b64decode(url.split(",")[1]), raw)
            return {"actions": []}
        token = binding_scope.set(scope)
        try:
            with patch.object(backend, "_run_request", side_effect=lambda _, request: request(exchange)):
                self.assertEqual(backend.bind_actions("inspect", [{"id": "look"}]), [])
        finally:
            binding_scope.reset(token)
        self.configure("marked", source(key, "image"), audiences=("astrbot",))
        self.assertEqual(outcomes.read(*scope)[0]["post_action"]["state"], "expired_or_revoked")
        self.assertFalse(ledger.events().result()[-1].acknowledged)

    def test_compound_source_ages_fields_independently(self):
        key = "ex:agg:agg.snapshot"
        self.configure("multi", source(key, "camera.objects[].id", "arm.value"))
        now = time.monotonic_ns()
        self.bus.publish_payload("agg.snapshot", source="agg", timestamp=time.time(),
            payload=dict(camera={"objects": [{"id": 1}]}, arm={"value": 2},
                         field_clocks={"camera": [now - 800_000_000, 200, "ok"],
                                       "arm": [now, 200, "ok"]}))
        row = self.ws.read("multi")["sources"][0]
        self.assertEqual(row["values"], {"camera.objects[].id": None, "arm.value": 2})
        self.assertGreaterEqual(row["field_age_ms"]["camera.objects[].id"], 800)
        self.assertEqual(row["field_errors"], {"camera.objects[].id": "field_stale_or_missing"})

    def test_saved_chinese_name_reloads_as_utf8(self):
        self.ws.change(0, dict(id="room", name="室内温度", consumers=["ex"],
                               sources=[source(self.left, "temperature")]))
        self.assertIn("室内温度", self.path.read_text(encoding="utf-8"))
        self.ws.reload()
        self.assertEqual(self.ws.assigned("ex")[0]["name"], "室内温度")

    def test_delivery_order_uses_bus_order_even_when_callbacks_are_reversed(self):
        self.configure("frames", source(self.left, "value"))
        def stage(epoch, seq):
            msg = TopicMessage("left.detections", time.time(), "left",
                               {"source_epoch": epoch, "value": seq}, seq=seq)
            return self.bus._stage_publish(msg.topic, msg)

        with patch("astrbot_ex.core.topic_bus.monotonic_ns", return_value=time.monotonic_ns()):
            earlier = stage("old", 99)
            later = stage("new", 1)
            later()
            earlier()
        self.assertEqual(self.ws.read("frames")["sources"][0]["values"]["value"], 1)

    def test_late_epoch_and_out_of_order_pending_frames(self):
        self.configure("frames", source(self.left, "value"))
        ctx = self.registry.get("left").plugin._astrbotex_context
        def send(epoch, seq):
            ctx.topic_bus.publish_payload("left.detections", source="sensor", seq=seq, timestamp=time.time(),
                                          payload={"source_epoch":epoch, "value":seq})
        with self.ws.lock:
            for epoch, seq in [("A", 10), ("A", 8), ("B", 1), ("B", 3), ("A", 11), ("B", 2)]:
                send(epoch, seq)
            row = self.ws.read("frames")["sources"][0]
        self.assertEqual(row["values"]["value"], 3)
        self.assertEqual(json.loads(row["source_epoch"])[1], "B")

    def test_plugin_only_receives_assigned_view_revisions(self):
        self.configure("det", source(self.left,"objects[].score"), audiences=("plugin:left",))
        own = self.registry.get("left").plugin._astrbotex_context
        other = self.registry.get("right").plugin._astrbotex_context
        topic = "worldstate.views.det"
        first, second = own.subscribe(topic), other.subscribe(topic)
        self.addCleanup(first.close)
        self.addCleanup(second.close)
        self.publish("left", 1, .5)
        self.ws.poll()
        self.assertEqual(first.take_latest().payload["sources"][0]["values"]["objects[].score"], [.5])
        self.assertIsNone(second.take_latest())
        self.assertIsNone(other.topic_bus.get_latest(topic))
        self.configure("det", source(self.left,"objects[].label"), audiences=("plugin:right",))
        self.ws.poll()
        self.assertIsNone(first.take_latest())
        self.assertEqual(second.take_latest().payload["sources"][0]["values"]["objects[].label"], ["left"])
        self.assertEqual(own.topic_bus.get_recent(topic), [])
        with self.assertRaisesRegex(ValueError, "reserved"):
            other.topic_bus.publish_payload(topic, source="right", timestamp=time.time(), payload={})

    def test_embedded_yolo_packet_image_stays_out_of_summary(self):
        import base64
        key = "ex:left:left.raw_packet"
        raw = bytes.fromhex("ffd8") + bytes(16000) + bytes.fromhex("ffd9")
        ctx = self.registry.get("left").plugin._astrbotex_context
        ctx.topic_bus.publish_payload("left.raw_packet", source="front", timestamp=time.time(), seq=20,
            payload={"frame_id": 9, "objects": [{"score": .8}], "jpeg_base64": base64.b64encode(raw).decode()})
        fields = next(s["fields"] for s in self.ws.catalog() if s["key"] == key)
        self.assertIn("image", fields)
        self.assertNotIn("jpeg_base64", fields)
        self.configure("raw", source(key, "image", "objects[].score"))
        values = self.ws.read("raw", "ex")["sources"][0]["values"]
        self.assertEqual(values["objects[].score"], [.8])
        self.assertEqual(values["image"]["frame"], "9")
        self.assertEqual(self.ws.image("raw", "ex", values["image"]), raw)

    def test_direct_providers_and_large_scan(self):
        from tests.mock_plugins import MockScanProvider, MockVisionProvider
        from astrbot_ex.core.models import RobotState, WorldState
        from astrbot_ex.core.perception_core import PerceptionCore

        class SideCamera(MockVisionProvider):
            id = "side_camera"

        class Lidar(MockScanProvider):
            def get_scan(self):
                scan = super().get_scan()
                scan.ranges = list(range(720))
                return scan

        primary, side, lidar = MockVisionProvider(), SideCamera(), Lidar()
        for kind, plugin in [("vision", primary), ("vision", side), ("scan", lidar)]:
            self.registry.register(kind, plugin)
            self.addCleanup(self.registry.unregister, plugin.id)
        self.registry.start_runtime()
        self.configure("direct", source("plugin:mock_vision:vision", "frame_id"),
                       source("plugin:side_camera:vision", "frame_id"),
                       source("plugin:mock_scan:scan", "ranges[]", "range_max_m"))
        core = PerceptionCore(registry=self.registry, event_bus=self.plugins.event_bus)
        core.on_observation = self.ws.provider_update
        core.update(RobotState(), WorldState(timestamp=time.time()))
        self.ws.poll()
        front, side_row, scan = self.ws.read("direct")["sources"]
        self.assertEqual(front["values"]["frame_id"], 1)
        self.assertEqual(primary.frame_id, 1)
        self.assertGreaterEqual(side_row["values"]["frame_id"], 1)
        self.assertEqual(scan["values"]["ranges[]"], list(range(256)))
        self.assertEqual(scan["values"]["range_max_m"], 12)
        self.assertEqual(scan["field_errors"], {"ranges[]": "array_truncated"})

    def test_model_image_offer_survives_new_frame_but_not_epoch_or_view_change(self):
        key = "plugin:left:front"
        self.configure("camera", source(key, "image"))
        with self.ws.lock:
            def frame(n, epoch):
                jpeg = bytes.fromhex("ffd8") + bytes([n]) + bytes.fromhex("ffd9")
                self.ws._record(key, [epoch], ({}, time.monotonic_ns(), n, jpeg), key)
                return jpeg
            raw = frame(1, 1)
            ref = self.ws.read("camera","astrbot")["sources"][0]["values"]["image"]
            frame(2, 1)
            self.assertEqual(self.ws.image("camera", "astrbot", ref), raw)
            with self.assertRaisesRegex(ValueError,"frame_unavailable"):
                self.ws.image("camera", "ex", ref)
            frame(1, 2)
            with self.assertRaisesRegex(ValueError,"frame_unavailable"):
                self.ws.image("camera", "astrbot", ref)
            self.configure("camera", source(key,"frame_id"), audiences=("ex",))
            with self.assertRaisesRegex(ValueError,"view_unavailable"):
                self.ws.image("camera", "astrbot", ref)
