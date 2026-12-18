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

    def test_servo_age_and_pwm_are_independent(self):
        keys = ["ros:jetmax_joint_interfaces/msg/JointState:/axis/" + axis
                for axis in ("arm_base", "arm_elbow", "gripper")]
        with self.ws.poll_lock:
            self.configure("joints", *(source(k, "joint") for k in keys))
            for idx, key in enumerate(keys):
                data = dict(joint=key.split("/")[-1], feedback_valid=idx == 0, receipt_age_ms=350 if not idx else None)
                self.ws._record(key, ["driver"], (data,time.monotonic_ns(),1,None), "state")
            self.assertEqual([r["reason"] for r in self.ws.read("joints")["sources"]],
                             ["stale", "feedback_invalid", None])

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
