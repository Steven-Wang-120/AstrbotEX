"""Read ROS sensors on the Nano, transmit latest images, accept frame-bound measurements.

stdout/stdin are a single SSH channel to the station. This process has no actuator clients.
"""

import argparse
import base64
from collections import deque
import hashlib
import json
import os
from pathlib import Path
import sys
import threading
import time
import uuid

import cv2
import numpy as np
import rclpy
from rclpy.qos import qos_profile_sensor_data
from jetmax_joint_interfaces.msg import JointState
from sensor_msgs.msg import CompressedImage, Image, CameraInfo

from astrbot_ex.fixed_wrist.bridge import accept, boot_id
from astrbot_ex.fixed_wrist.kinematics import JOINT_NAMES


def stamp(msg):
    return msg.sec * 10**9 + msg.nanosec


class NanoCapture:
    def __init__(self, node, profile, driver_config):
        self.node = node
        self.p = profile
        self.boot = boot_id()
        self.joints = {k: deque(maxlen=16) for k in JOINT_NAMES}
        self.colors = {}
        self.depth = {}
        self.info = {}
        self.lock = threading.Condition()
        self.epochs = {k: uuid.uuid4().hex for k in ("camera1", "camera2")}
        self.sources = {}
        self.last = {}
        self.driver_config = driver_config
        self.offset = time.time_ns() - time.monotonic_ns()
        for name in JOINT_NAMES:
            node.create_subscription(
                JointState,
                f"/jetmax_hw/{name}/state",
                self.joint,
                qos_profile_sensor_data,
            )
        for cam, topic in (
            ("camera1", self.p["base_rgb_topic"]),
            ("camera2", self.p["wrist_rgb_topic"]),
        ):
            node.create_subscription(
                CompressedImage,
                topic,
                self.receiver(cam, topic),
                qos_profile_sensor_data,
            )
        if self.p.get("aligned_depth_topic"):
            node.create_subscription(
                Image,
                self.p["aligned_depth_topic"],
                self.on_depth,
                qos_profile_sensor_data,
            )
            node.create_subscription(
                CameraInfo,
                self.p["base_info_topic"],
                self.on_info,
                qos_profile_sensor_data,
            )

    def receiver(self, camera, topic):
        def receive(message):
            peers = self.node.get_publishers_info_by_topic(topic)
            if len(peers) != 1:
                return
            endpoint = bytes(peers[0].endpoint_gid)
            if not endpoint:
                return
            self.image(camera, message, endpoint)

        return receive

    def on_info(self, msg):
        if msg.header.frame_id != self.p[
            "base_header_frame"
        ] or msg.distortion_model not in ("plumb_bob", "rational_polynomial"):
            return
        with self.lock:
            self.info[stamp(msg.header.stamp)] = dict(
                width=msg.width,
                height=msg.height,
                fx=msg.k[0],
                fy=msg.k[4],
                cx=msg.k[2],
                cy=msg.k[5],
                model="BROWN_CONRADY_K6",
                coeff=list(msg.d),
            )
            while len(self.info) > 4:
                self.info.pop(next(iter(self.info)))
            self.lock.notify_all()

    def on_depth(self, msg):
        if (
            msg.header.frame_id != self.p["aligned_depth_frame"]
            or msg.encoding != "32FC1"
        ):
            return
        if msg.step < msg.width * 4 or len(msg.data) != msg.height * msg.step:
            return
        dtype = ">f4" if msg.is_bigendian else "<f4"
        z = np.ndarray(
            (msg.height, msg.width), dtype=dtype, buffer=msg.data, strides=(msg.step, 4)
        )
        mm = np.zeros(z.shape, np.uint16)
        valid = np.isfinite(z) & (z > 0) & (z < 65.0)
        mm[valid] = np.rint(z[valid] * 1000).astype(np.uint16)
        ok, data = cv2.imencode(".png", mm)
        if ok:
            with self.lock:
                self.depth[stamp(msg.header.stamp)] = base64.b64encode(data).decode()
                while len(self.depth) > 4:
                    self.depth.pop(next(iter(self.depth)))
                self.lock.notify_all()

    def joint(self, msg):
        if msg.joint not in self.joints:
            return
        with self.lock:
            values = self.joints[msg.joint]
            ts = stamp(msg.received_at)
            if (
                msg.backend != "real"
                or msg.phase != "idle"
                or not msg.feedback_valid
                or not getattr(msg, "session_id", None)
            ):
                values.clear()
            elif not values or values[-1][0] != ts:
                values.append((ts, msg.position_raw, msg.session_id))
            self.lock.notify_all()

    def pose(self, wall):
        raw, sessions = [], set()
        for name in JOINT_NAMES:
            history = self.joints[name]
            past = [s for s in history if s[0] <= wall]
            future = [s for s in history if s[0] >= wall]
            if not past or not future:
                return None, None
            a, b = past[-1], future[0]
            if (
                b[0] - a[0] > 200_000_000
                or abs(b[1] - a[1]) > self.p.get("settle_raw", 0)
                or a[2] != b[2]
            ):
                return None, None
            sessions.add(a[2])
            weight = (wall - a[0]) / max(1, b[0] - a[0])
            raw.append(a[1] + (b[1] - a[1]) * weight)
        return (raw, sessions.pop()) if len(sessions) == 1 else (None, None)

    def image(self, cam, msg, gid):
        now = time.monotonic_ns()
        offset = time.time_ns() - now
        wall = stamp(msg.header.stamp)
        with self.lock:
            if (
                abs(offset - self.offset) > 5_000_000
                or gid != self.sources.get(cam)
                or wall < self.last.get(cam, 0)
            ):
                self.epochs[cam] = uuid.uuid4().hex
                self.colors.pop(cam, None)
                if abs(offset - self.offset) > 5_000_000:
                    self.depth.clear()
                    for history in self.joints.values():
                        history.clear()
            elif wall == self.last.get(cam):
                return
            self.sources[cam] = gid
            self.last[cam] = wall
            self.offset = offset
            self.colors.setdefault(cam, deque(maxlen=8)).append(
                (
                    wall,
                    wall - offset,
                    bytes(msg.data),
                    msg.header.frame_id,
                    self.epochs[cam],
                )
            )
            self.lock.notify_all()

    def next_frame(self, seen):
        with self.lock:
            while rclpy.ok():
                candidates = [
                    (cam, val)
                    for cam, history in self.colors.items()
                    for val in reversed(history)
                ]
                # Serve both cameras. Prefer the newest already paired exposure in each queue.
                candidates.sort(key=lambda item: seen.get(item[0], ("", 0))[1])
                diagnostic = None
                for cam, val in candidates:
                    wall, t, raw, header, epoch = val
                    if epoch == seen.get(cam, ("", 0))[0] and wall <= seen[cam][1]:
                        continue
                    age = time.monotonic_ns() - t
                    coded = cam == "camera1"
                    pose, session = (
                        self.pose(wall)
                        if self.p.get("settle_raw") is not None
                        else (None, None)
                    )
                    depth = self.depth.get(wall) if coded else None
                    ready = pose is not None and (
                        not coded or depth and wall in self.info
                    )
                    if not ready and (age < 100_000_000 or diagnostic is not None):
                        continue
                    ident = dict(
                        camera_id=cam,
                        source_epoch=epoch,
                        stream_id=header or cam,
                        frame_id=str(wall),
                    )
                    verified = (
                        self.p.get("capture_timing_verified") is True
                        and pose is not None
                        and self.driver_config.is_file()
                        and hashlib.sha256(self.driver_config.read_bytes()).hexdigest()
                        == self.p.get("driver_config_sha256")
                        and header
                        == self.p[
                            "base_header_frame" if coded else "wrist_header_frame"
                        ]
                    )
                    frame = dict(
                        origin="nano",
                        boot=self.boot,
                        identity=ident,
                        sha256=hashlib.sha256(raw).hexdigest(),
                        jpeg=base64.b64encode(raw).decode(),
                        captured_ns=t - 20_000_000 if coded else t,
                        raw=pose,
                        driver=session,
                        validated_exposure=verified,
                        depth_key=ident if depth else None,
                        depth_png_mm=depth,
                        intrinsics=self.info.get(wall)
                        if coded
                        else self.p.get("wrist_intrinsics"),
                        device=self.p["camera_serial"]
                        if coded
                        else self.p["wrist_device"],
                    )
                    if ready:
                        seen[cam] = (epoch, wall)
                        return frame
                    diagnostic = (cam, epoch, wall, frame)
                if diagnostic:
                    cam, epoch, wall, frame = diagnostic
                    seen[cam] = (epoch, wall)
                    return frame
                self.lock.wait(0.01)
        raise RuntimeError("ROS shutdown")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--planner-socket", required=True)
    p.add_argument("--events", type=Path)
    p.add_argument("--profile", type=Path, required=True)
    p.add_argument("--driver-config", type=Path, required=True)
    p.add_argument("--data-root", type=Path, required=True)
    p.add_argument("--max-frames", type=int, default=0)
    a = p.parse_args()
    if a.max_frames < 0:
        p.error("negative frame count")
    os.umask(0o077)
    rclpy.init()
    node = rclpy.create_node("jetmax_fixed_wrist_capture")
    c = NanoCapture(
        node, json.loads(a.profile.read_text())["fixed_wrist"], a.driver_config
    )
    thread = threading.Thread(target=rclpy.spin, args=(node,), daemon=True)
    thread.start()
    seen = {}
    log = a.events.open("a") if a.events else None
    try:
        count = 0
        while rclpy.ok() and (not a.max_frames or count < a.max_frames):
            frame = c.next_frame(seen)
            frame["planner_socket"] = a.planner_socket
            print(json.dumps(frame, separators=(",", ":")), flush=True)
            line = sys.stdin.buffer.readline()
            if not line:
                break
            row = accept(a.data_root / "fixed_wrist", frame, json.loads(line))
            count += 1
            if log:
                print(
                    json.dumps(
                        dict(
                            identity=row["identity"],
                            sha256=row["sha256"],
                            captured_ns=row["captured_ns"],
                            received_ns=row["received_ns"],
                            validated_exposure=row["validated_exposure"],
                            driver=row["driver"],
                            reasons=row["reasons"],
                        )
                    ),
                    file=log,
                    flush=True,
                )
    finally:
        if log:
            log.close()
        rclpy.shutdown()
        thread.join(2)


if __name__ == "__main__":
    main()
