"""Sample both existing compressed-image topics and joint states. No command clients."""

import argparse
import hashlib
import json
import math
import time
from pathlib import Path

import rclpy
from jetmax_joint_interfaces.msg import JointState
from rclpy.qos import qos_profile_sensor_data
from sensor_msgs.msg import CompressedImage


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    parser.add_argument("--seconds", type=float, default=12)
    parser.add_argument("--frames", type=int, default=12)
    parser.add_argument("--profile", type=Path, help="Use camera topics and mode from the deployed profile")
    args = parser.parse_args()
    cameras = {"camera1": "/camera/color/image_raw/compressed", "camera2": "/camera2/image_raw/compressed"}
    if args.profile:
        from astrbot_ex.fixed_wrist import active_cameras
        profile = json.loads(args.profile.read_text())["fixed_wrist"]
        cameras = {cam: profile["base_rgb_topic" if cam == "camera1" else "wrist_rgb_topic"]
                   for cam in active_cameras(profile)}
    args.output.mkdir(parents=True, exist_ok=False)
    rclpy.init()
    node = rclpy.create_node("fixed_wrist_readonly")
    counts = {}
    with (args.output / "observations.jsonl").open("w") as log:

        def bind(name, kind, topic):
            def collect(msg):
                index = counts.get(name, 0)
                if index >= args.frames:
                    return
                recv = time.monotonic_ns()
                if kind is CompressedImage:
                    stamp = msg.header.stamp
                    data = bytes(msg.data)
                    filename = f"{name}-{index:03d}.jpg"
                    (args.output / filename).write_bytes(data)
                    row = dict(
                        file=filename,
                        frame_id=msg.header.frame_id,
                        sha256=hashlib.sha256(data).hexdigest(),
                        format=msg.format,
                    )
                else:
                    stamp = msg.published_at
                    fields = (
                        "joint",
                        "session_id",
                        "phase",
                        "goal_id",
                        "position_raw",
                        "control_enabled",
                        "motion_configured",
                        "feedback_valid",
                        "backend",
                        "command_written",
                        "last_written_deg",
                        "tolerance_raw",
                        "write_started_ns",
                        "write_finished_ns",
                    )
                    row = {key: getattr(msg, key, None) for key in fields}
                    row["abi_missing"] = [
                        key for key in fields if not hasattr(msg, key)
                    ]
                    if not isinstance(
                        row["last_written_deg"], (int, float)
                    ) or not math.isfinite(row["last_written_deg"]):
                        row["last_written_deg"] = None
                row.update(
                    source=name,
                    header_ns=stamp.sec * 10**9 + stamp.nanosec,
                    received_monotonic_ns=recv,
                    received_wall_ns=time.time_ns(),
                )
                print(json.dumps(row), file=log, flush=True)
                counts[name] = index + 1

            node.create_subscription(kind, topic, collect, qos_profile_sensor_data)

        for camera, topic in cameras.items():
            bind(camera, CompressedImage, topic)
        for joint in ("arm_base", "arm_shoulder", "arm_elbow", "gripper"):
            bind(joint, JointState, f"/jetmax_hw/{joint}/state")
        end = time.monotonic() + args.seconds
        while time.monotonic() < end and sum(counts.values()) < (4 + len(cameras)) * args.frames:
            rclpy.spin_once(node, timeout_sec=0.1)
    node.destroy_node()
    rclpy.shutdown()
    print(json.dumps(counts))


if __name__ == "__main__":
    main()
