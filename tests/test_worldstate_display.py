import json
from types import SimpleNamespace

from astrbot_ex.worldstate.display import describe


def test_named_sources_keep_wire_paths_and_withhold_unknown_names(tmp_path):
    key = "ex:reader:reader.state"
    metadata = {"reader": {"labels": {key: {"name": "温度计", "fields": {"temp": ["温度", "摄氏度"]}}}}}
    service = SimpleNamespace(path=tmp_path / "views.json",
                              plugins=SimpleNamespace(view_metadata=lambda: metadata))
    rows = [{"key": key}, {"key":"ex:other:other.a", "label":"plugin_123"}]
    describe(service, rows)
    assert rows[0]["display"]["fields"]["temp"] == ["温度", "摄氏度"]
    assert rows[1]["display"]["name"] is None
    (tmp_path/"worldstate_labels.json").write_text(json.dumps({"ex:other:other.a":{
        "name":"温度传感器","fields":{"v":["空气温度","摄氏度"],"key":["设备_标识", ""],"stamp":["时钟","ns"]}}}))
    describe(service, rows)
    assert rows[1]["display"] == {"name":"温度传感器","fields":{"v":["空气温度","摄氏度"]}}
