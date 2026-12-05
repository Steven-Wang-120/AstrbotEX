"""Names and units for the dashboard. The wire contract keeps its original field paths."""
import json
import re


def readable(value):
    return (isinstance(value, str) and len(value) <= 64 and
            re.fullmatch(r"[\u3400-\u9fff，、（） ·]+", value) and bool(value.strip()))


CAMERAS = {"plugin:worldstate:camera1": "基座相机", "plugin:worldstate:camera2": "腕部相机",
           "ros:sensor_msgs/msg/CompressedImage:/camera/color/image_raw/compressed": "基座相机原始画面",
           "ros:sensor_msgs/msg/CompressedImage:/camera2/image_raw/compressed": "腕部相机原始画面"}
JOINTS = {"arm_base": "基座关节", "arm_shoulder": "肩关节", "arm_elbow": "肘关节", "gripper": "夹爪"}
JOINT_FIELDS = {"position_raw": ("驱动上报位置", "刻度"), "target_raw": ("目标位置", "刻度"),
                "target_deg": ("指令角度", "度"), "feedback_valid": ("反馈有效", ""),
                "command_written": ("指令已写入", "")}
UNITS = {"", "度", "米", "秒", "毫米", "厘米", "摄氏度", "刻度", "个", "米每秒", "弧度", "像素", "百分比", "毫秒"}


def describe(service, sources):
    # Installation-specific labels also cover arbitrary ROS topics and EX fields.
    try:
        labels = json.loads(service.path.with_name("worldstate_labels.json").read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        labels = {}
    if not isinstance(labels, dict):
        labels = {}
    for source in sources:
        key = source["key"]
        custom = labels.get(key, {})
        custom = custom if isinstance(custom, dict) else {}
        title = CAMERAS.get(key) or source.get("label")
        fields = {}
        if key == "ex:worldstate:worldstate.snapshot":
            title = "机器人当前观测"
            fields = {"active": ("观测已启用", ""), "snapshot.all_joints_idle": ("全部关节空闲", ""),
                      "snapshot.max_joint_skew_ms": ("关节采样最大时间差", "毫秒"),
                      "snapshot.chassis.chassis_odom_fresh": ("底盘里程计数据有效", ""),
                      "snapshot.navigation.nav2_active": ("导航已启用", "")}
            for joint, label in JOINTS.items():
                prefix = "snapshot.joints." + joint
                fields[prefix + ".feedback_valid"] = (label + "反馈有效", "")
                if joint != "gripper":
                    fields[prefix + ".position_raw.value"] = (label + "实测位置", "刻度")
                else:
                    fields[prefix + ".last_written_deg.value"] = ("夹爪上次写入角度", "度")
        if key == "ex:worldstate:worldstate.health":
            title, fields = "感知来源状态", {"active": ("观测已启用", "")}
            for port, label in {"camera":"基座相机","camera2":"腕部相机","odom":"底盘里程计",
                                "joint_base":"基座关节","joint_shoulder":"肩关节",
                                "joint_elbow":"肘关节","joint_gripper":"夹爪"}.items():
                fields[f"sources.{port}.age_ms"] = (label + "数据接收时长", "毫秒")
        if key in CAMERAS or source.get("message_type") == "sensor_msgs/msg/CompressedImage":
            fields["image"] = ("相机画面", "")
        for joint, name in JOINTS.items():
            if key == f"ros:jetmax_joint_interfaces/msg/JointState:/jetmax_hw/{joint}/state":
                title, fields = name, JOINT_FIELDS.copy()
                break
        if key.endswith(":scan") and key.startswith("plugin:"):
            fields.update({"range_min_m": ("最小量程", "米"), "range_max_m": ("最大量程", "米"),
                           "ranges[]": ("测量距离", "米")})
        if key.endswith(":vision") and key.startswith("plugin:"):
            fields.update({"entities[].confidence": ("识别置信度", "百分比"),
                           "entities[].bearing_deg": ("目标方位角", "度"), "entities[].range_m": ("目标距离", "米")})
        if "image" in source.get("fields", []):
            fields["image"] = ("相机画面", "")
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
