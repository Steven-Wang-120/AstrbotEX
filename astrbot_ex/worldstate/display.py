"""Names and units for the dashboard. The wire contract keeps its original field paths."""
import json
import re


def readable(value):
    return (isinstance(value, str) and len(value) <= 64 and
            re.fullmatch(r"[\u3400-\u9fff，、（） ·]+", value) and bool(value.strip()))


UNITS = {"", "度", "米", "秒", "毫米", "厘米", "摄氏度", "刻度", "个", "米每秒", "弧度", "像素", "百分比", "毫秒"}


def describe(service, sources):
    # Installation-specific labels also cover arbitrary ROS topics and EX fields.
    try:
        labels = json.loads(service.path.with_name("worldstate_labels.json").read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        labels = {}
    if not isinstance(labels, dict):
        labels = {}
    defaults = {}
    for metadata in service.plugins.view_metadata().values():
        defaults.update(metadata.get("labels", {}))
    for source in sources:
        key = source["key"]
        title = source.get("label")
        fields = {}
        if key.endswith(":scan") and key.startswith("plugin:"):
            fields.update({"range_min_m": ("最小量程", "米"), "range_max_m": ("最大量程", "米"),
                           "ranges[]": ("测量距离", "米")})
        if key.endswith(":vision") and key.startswith("plugin:"):
            fields.update({"entities[].confidence": ("识别置信度", "百分比"),
                           "entities[].bearing_deg": ("目标方位角", "度"), "entities[].range_m": ("目标距离", "米")})
        if "image" in source.get("fields", []):
            fields["image"] = ("相机画面", "")
        # Installation labels override plugin defaults without renaming wire fields.
        for custom in (defaults.get(key), labels.get(key)):
            if not isinstance(custom, dict):
                continue
            if readable(custom.get("name")):
                title = custom["name"]
            configured = custom.get("fields")
            if isinstance(configured, dict):
                for path, pair in configured.items():
                    if (isinstance(pair, list) and len(pair) == 2 and readable(pair[0])
                            and isinstance(pair[1], str) and pair[1] in UNITS):
                        fields[path] = pair
        source["display"] = {"name": title if readable(title) else None, "fields": fields}
    return sources
