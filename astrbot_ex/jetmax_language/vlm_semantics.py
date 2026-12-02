"""Ground a proposed action in a specific instruction and independent camera objects."""
from decimal import Decimal
import json
import re
import unicodedata

from .models import StepProblem

def _integer(token, kind):
    if len(token) > 12:
        return None
    if kind == "decimal":
        return int(token) if token.isdecimal() else None
    # Read Chinese place-value numerals such as 六百五十 and 一千二百.
    total = section = digit = 0
    for char in token:
        value = int(unicodedata.numeric(char))
        if value == 10000:
            total += (section + digit or 1) * value
            section = digit = 0
        elif value >= 10:
            section += (digit or 1) * value
            digit = 0
        else:
            digit = digit * 10 + value
    return total + section + digit



_ALIASES = {"raw": ("raw", "刻度", "原始值"), "ms": ("ms", "毫秒", "milliseconds"),
            "pwm_deg": ("pwm_deg", "deg", "degrees", "°", "度"),
            "m/s": ("m/s", "米/秒", "米每秒"), "rad/s": ("rad/s", "弧度/秒", "弧度每秒"),
            "m": ("m", "米"), "rad": ("rad", "弧度")}
_UNITS = {alias: unit for unit, names in _ALIASES.items() for alias in names}
_NUM = r"(?:\d+(?:\.\d+)?|\.\d+|[零〇一二两三四五六七八九十百千万]+)"
_RELATIVE = re.compile(r"relative|delta|decrease|reduce|increase|increment|相对|增加|减少|增量|前移|后移|再转", re.I)


def check_step_text(text):
    cancel = (r"不要|不得|禁止|别(?:动|转|抓|放|执行|移动)|不(?:要|许|准|移动|转动|执行)|"
              r"停止|急停|撤销|取消|停下|\b(?:stop|cancel|abort|never|do not|don['’]t|must not)\b")
    if re.search(cancel, text, re.I):
        raise StepProblem("rejected", "negative_or_stop_instruction")
    if re.search(r"然后|接着|随后|再(?:抓|放|移到)|\b(?:and then|and afterwards|followed by)\b", text, re.I):
        raise StepProblem("need_intent", "more_than_one_step")
    if re.search(r"(?<=\d)[,，_](?=\d)", text):
        raise StepProblem("need_intent", "ambiguous_number_separator")


def relative_instruction(text):
    return bool(_RELATIVE.search(text))


def _quantities(text, declared_units):
    names = dict(_UNITS)
    for unit in declared_units:
        if isinstance(unit, str) and unit not in ("ref", "1", "text", "frame_id") and 0 < len(unit) <= 40:
            names.setdefault(unit.casefold(), unit)
    pattern = r"(?<![\d.eE])([+\-−负正]?)\s*(" + _NUM + r")\s*(" + "|".join(
        re.escape(x) for x in sorted(names, key=len, reverse=True)) + r")(?![a-z_/])"
    for match in re.finditer(pattern, text, re.I):
        sign, digits, alias = match.groups()
        try:
            value = Decimal(digits)
        except ArithmeticError:
            value = _integer(digits, "chinese")
        if value is None:
            continue
        negative_verb = re.search(r"(?:减少|降低|减小|后退|向后|decrease|reduce|minus|negative|backward)\s*$", text[:match.start()], re.I)
        if sign in ("-", "−", "负") or negative_verb:
            value = -value
        yield names[alias.casefold()], value, match.span()


def fields_and_units(params, units, prefix=""):
    for field, value in params.items():
        name = prefix + field
        if field == "destination_pose" and isinstance(value, dict):
            pose_units = {"frame_id":"frame_id", "x_m":"m","y_m":"m","z_m":"m","yaw_rad":"rad"}
            yield from fields_and_units(value, pose_units, name + ".")
        else:
            yield name, value, units.get(field)


def check_named_joint(text, entry):
    if entry.get("owner_plugin") != "jetmax_joint":
        return
    patterns = {"arm_base": r"底座|基座|转台|arm_base|\bbase\b", "arm_shoulder": r"肩|大臂|shoulder",
                "arm_elbow": r"肘|小臂|elbow", "gripper": r"夹爪|夹具|gripper"}
    named = [joint for joint, pattern in patterns.items() if re.search(pattern, text, re.I)]
    if not named or len(named) != 1 or "jetmax." + named[0] not in entry["resources"]:
        raise StepProblem("need_intent", "joint_not_explicit_or_mismatched")


def ground_params(text, params, units, defaults=None):
    """Require explicit, signed values and units, or an exact frozen policy default."""
    check_step_text(text)
    evidence, used = [], set()
    fields = list(fields_and_units(params, units))
    quantities = list(_quantities(text, [u for _, _, u in fields]))
    defaults = defaults or {}
    no_default = {"frame_id", "target_ref", "target_query", "destination_region_ref", "station_ref"}
    axes = {"x_m":"x", "y_m":"y", "z_m":"z", "dx_m":"x", "dy_m":"y",
            "vx_mps":"x", "vy_mps":"y", "vx_m_s":"x", "vy_m_s":"y"}
    for name, value, unit in fields:
        field = name.split(".")[-1]
        default = (name == field and field not in no_default and field in defaults and
                   type(defaults[field]) is type(value) and defaults[field] == value)
        if type(value) in (int, float):
            candidates = [(index, span) for index, (kind, number, span) in enumerate(quantities)
                          if index not in used and kind == unit and number == Decimal(str(value))]
            if not candidates:
                if default:
                    evidence.append({"field":name, "source":"frozen_profile"})
                    continue
                raise StepProblem("need_intent", "missing_explicit_value_or_unit:" + name)
            # If two axes/tolerances share a unit, bind by their named field rather than number order.
            same_unit = sum(u == unit and isinstance(v, (int, float)) for _, v, u in fields)
            if same_unit > 1:
                axis = axes.get(field)
                labels = [re.escape(field)]
                aliases = {"xy_tolerance_m":"位置容差", "yaw_tolerance_rad":"航向容差",
                           "yaw_rad":"航向", "dyaw_rad":"相对航向", "standoff_m":"停靠距离",
                           "max_align_error_m":"对齐误差"}
                if field in aliases:
                    labels.append(aliases[field])
                if axis:
                    labels.append(r"(?:v|d)?" + axis + r"(?:轴|方向)?")
                pattern = "(?:" + "|".join(labels) + r")\s*[=:：]?\s*$"
                candidates = [(i, span) for i, span in candidates if re.search(pattern, text[:span[0]], re.I)]
                if not candidates:
                    raise StepProblem("need_intent", "field_not_grounded:" + name)
            index, span = candidates[0]
            used.add(index)
            evidence.append({"field": name, "text_span": list(span)})
        elif isinstance(value, str) and field != "mode":
            pos = text.casefold().find(value.casefold())
            if pos < 0:
                if default:
                    evidence.append({"field":name, "source":"frozen_profile"})
                    continue
                raise StepProblem("need_intent", "reference_not_in_instruction:" + name)
            evidence.append({"field": name, "text_span": [pos, pos + len(value)]})
    if any(index not in used for index in range(len(quantities))):
        raise StepProblem("need_intent", "ambiguous_extra_quantity")
    return evidence

def resolve_object(snapshot, ref, text=None):
    if not isinstance(ref, dict):
        raise StepProblem("wait_observation", "invalid_target_ref")
    camera = snapshot.get("cameras", {}).get(ref.get("camera_id"), {})
    if ref.get("source_epoch") != camera.get("source_epoch"):
        raise StepProblem("wait_observation", "target_epoch_changed")
    objects = camera.get("objects", [])
    found = [item for item in objects if item.get("target_ref") == ref]
    if len(found) != 1:
        raise StepProblem("wait_observation", "target_not_present")
    if text is not None:
        camera_names = {"camera1":r"camera\s*1|相机\s*[1一]|主相机|基座相机",
                        "camera2":r"camera\s*2|相机\s*[2二两]|腕部相机"}
        named_cameras = [key for key, pattern in camera_names.items() if re.search(pattern, text, re.I)]
        if named_cameras and named_cameras != [ref["camera_id"]]:
            raise StepProblem("need_intent", "camera_not_grounded")
        colors = {"red":"红", "green":"绿", "blue":"蓝", "black":"黑", "white":"白", "yellow":"黄",
                  "orange":"橙", "purple":"紫", "pink":"粉", "brown":"棕", "gray":"灰"}
        named_colors = [name for name, zh in colors.items() if zh in text or
                        re.search(r"\b" + name + r"\b", text, re.I)]
        def color_match(item):
            color = str(item.get("color", "")).casefold()
            return not named_colors or (len(named_colors) == 1 and
                    (color == named_colors[0] or colors[named_colors[0]] in color))
        if not color_match(found[0]):
            raise StepProblem("need_intent", "target_color_not_grounded")
        label = found[0].get("label") or found[0].get("class_name")
        identifier = str(ref["object_id"])
        named = label and label.casefold() in text.casefold()
        by_id = bool(re.search(r"(?<![a-zA-Z0-9_-])" + re.escape(identifier) + r"(?![a-zA-Z0-9_-])", text))
        if not named and not by_id:
            raise StepProblem("need_intent", "target_not_grounded")
        cameras = snapshot.get("cameras", {})
        views = [camera] if named_cameras else list(cameras.values())
        matches = [item for view in views for item in view.get("objects", []) if color_match(item) and
                   ((item.get("target_ref") or {}).get("object_id") == ref["object_id"] if by_id else
                    (item.get("label") or item.get("class_name")) == label)]
        if len(matches) != 1:
            raise StepProblem("need_intent", "ambiguous_target")
    return found[0]


def prompt_messages(instruction, payload, image_parts):
    return [{"role":"system","content":instruction},
            {"role":"user","content":[{"type":"text", "text":json.dumps(
                payload, ensure_ascii=False, allow_nan=False, separators=(",", ":"))}, *image_parts]}]


def model_summary(snapshot):
    def select(value, names):
        return {key: value[key] for key in names if key in value}
    joint_fields = ("source_epoch", "sensor_origin", "feedback_valid", "position_raw", "phase",
                    "abi_status", "receipt_age_ms")
    camera_fields = ("source_epoch", "sensor_origin", "pairing", "status")
    object_fields = ("target_ref", "label", "class_name", "color", "camera_position_m")
    cameras = {}
    for key, camera in snapshot.get("cameras", {}).items():
        cameras[key] = {**select(camera, camera_fields),
                        "raw_pairing":(camera.get("raw") or {}).get("pairing"),
                        "objects": [select(obj, object_fields) for obj in (camera.get("objects") or [])]}
    return {"joints": {key: select(joint, joint_fields) for key, joint in snapshot.get("joints", {}).items()},
            "cameras": cameras,
            "chassis": select(snapshot.get("chassis", {}), ("chassis_odom_fresh", "odom", "base_model")),
            "navigation": select(snapshot.get("navigation", {}), ("slam_tracking_ok", "nav2_active")),
            "stale_sources": snapshot.get("stale_sources", [])}
