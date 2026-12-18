import base64
import importlib.util
from pathlib import Path
from types import SimpleNamespace as NS
import sys
from unittest.mock import patch

from astrbot_ex.core.topic_bus import TopicBus
from astrbot_ex.worldstate.sources import topic_fields

ROOT = Path(__file__).resolve().parents[1] / "plugins/vision/astrbotex_embedded_yolo_vision_plugin"


def module(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / (name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    imports = {"packet_builder": module("worker/packet_builder")} if name == "worker/instances" else {}
    with patch.dict(sys.modules, imports):
        spec.loader.exec_module(mod)
    return mod


def test_id_association_and_independent_marked_packet():
    def tensor(data):
        t = NS(tolist=lambda: data)
        t.cpu = lambda: t
        return t
    boxes = NS(xyxy=tensor([[1, 2, 20, 30], [30, 3, 55, 30]]),
               cls=tensor([0, 0]), conf=tensor([.95, .89]))
    result = NS(boxes=boxes, masks=None, names={0: "cup"})
    tracker = module("worker/instances").Instances()
    objects, _ = tracker.update(result, 1, 80)
    assert [o["track_id"] for o in objects] == ["1", "2"]
    boxes.xyxy = tensor([[32, 2, 54, 29], [2, 1, 20, 30]])
    tracked, _ = tracker.update(result, 2, 80)
    assert [o["track_id"] for o in tracked] == ["2", "1"]
    bus = TopicBus()
    adapter = module("topic_adapter").TopicAdapter(NS(topic_bus=bus),
        {"publish_topics": True, "topic_prefix": "cam"}, None)
    raw, marked = [base64.b64encode(b"\xff\xd8" + b + b"\xff\xd9").decode() for b in (b"A", b"B")]
    packet = dict(timestamp=123., source_epoch="worker", frame_id=2, objects=tracked, jpeg_base64=raw)
    adapter.publish(packet, marked)
    original = bus.get_latest("cam.raw_packet").payload
    overlay = bus.get_latest("cam.annotated_packet").payload
    assert original == packet and overlay["annotated"]
    assert topic_fields(original)[1] == raw and topic_fields(overlay)[1] == marked
    assert not any("base64" in k for k in topic_fields(overlay)[0])
    assert overlay["objects"] == original["objects"] and overlay["source_epoch"] == "worker"
