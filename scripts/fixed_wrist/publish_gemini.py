"""Publish factory-registered Gemini depth and native RGB with a common exposure key."""

from array import array
from collections import deque
from queue import Empty, Full, Queue
import threading
import time
import argparse

import numpy as np
import pyorbbecsdk as ob
import rclpy
from rclpy.qos import qos_profile_sensor_data
from sensor_msgs.msg import CameraInfo, CompressedImage, Image

from capture_rgbd import calibration, raw_depth, video_profiles


from gemini_registration import FactoryRegistration


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--serial", required=True)
    args = parser.parse_args()
    rclpy.init()
    node = rclpy.create_node("fixed_wrist_gemini_capture")
    prefix = "/jetmax_real/gemini305/fixed_wrist/"
    rgb = node.create_publisher(
        CompressedImage, prefix + "rgb/compressed", qos_profile_sensor_data
    )
    depth = node.create_publisher(
        Image, prefix + "aligned_z_m", qos_profile_sensor_data
    )
    info = node.create_publisher(
        CameraInfo, prefix + "camera_info", qos_profile_sensor_data
    )
    ctx = ob.Context()
    ctx.set_uvc_backend_type(ob.OBUvcBackendType.V4L2)
    devices = ctx.query_devices()
    found = [
        devices.get_device_by_index(i)
        for i in range(devices.get_count())
        if devices.get_device_pid_by_index(i) == 0x0840
    ]
    (dev,) = [
        d for d in found if d.get_device_info().get_serial_number() == args.serial
    ]
    pipe = ob.Pipeline(dev)
    colors = video_profiles(pipe, ob.OBSensorType.COLOR_SENSOR)
    depths = video_profiles(pipe, ob.OBSensorType.DEPTH_SENSOR)
    candidates = [
        (c, d)
        for c in colors
        for d in depths
        if (c.get_width(), c.get_height(), d.get_width(), d.get_height())
        == (640, 480, 640, 480)
        and c.get_fps() == d.get_fps()
        and d.get_format().name == "Y16"
        and c.get_format().name in ("MJPG", "MJPEG")
    ]
    for c, d in sorted(candidates, key=lambda pair: abs(pair[0].get_fps() - 10)):
        config = ob.Config()
        config.enable_stream(c)
        config.enable_stream(d)
        config.set_frame_aggregate_output_mode(
            ob.OBFrameAggregateOutputMode.FULL_FRAME_REQUIRE
        )
        try:
            pipe.enable_frame_sync()
            pipe.start(config)
            break
        except ob.OBError:
            continue
    else:
        raise RuntimeError(
            "Gemini synchronous RGB-D unavailable; camera may already be owned"
        )
    # Keep acquiring while CPU registration and ROS serialization process the previous pair.
    # Bound the handoff to one complete, timestamp-paired exposure.
    latest = Queue(maxsize=1)
    stopping = threading.Event()

    def acquire():
        colors, depths = deque(maxlen=4), deque(maxlen=4)
        last_rgb = last_depth = 0
        try:
            while not stopping.is_set():
                group = pipe.wait_for_frames(500)
                if not group or not group.get_color_frame() or not group.get_depth_frame():
                    continue
                colors.append(group.get_color_frame())
                depths.append(group.get_depth_frame())
                pairs = [(c.get_system_timestamp_us(), d.get_system_timestamp_us(), c, d)
                         for c in colors for d in depths
                         if c.get_system_timestamp_us() > last_rgb and d.get_system_timestamp_us() > last_depth
                         and abs(c.get_system_timestamp_us()-d.get_system_timestamp_us()) <= 20000]
                if not pairs:
                    continue
                pair = max(pairs, key=lambda v: (min(v[0],v[1]), -abs(v[0]-v[1])))
                last_rgb, last_depth = pair[:2]
                try:
                    latest.put_nowait(pair)
                except Full:
                    try:
                        latest.get_nowait()
                    except Empty:
                        pass
                    latest.put_nowait(pair)
        finally:
            stopping.set()

    reader = threading.Thread(target=acquire, daemon=True)
    registration = FactoryRegistration()
    published = 0
    reader.start()
    try:
        while rclpy.ok() and not stopping.is_set():
            try:
                last_rgb, last_depth, c, d = latest.get(timeout=.5)
            except Empty:
                continue
            cp, dp = [x.get_stream_profile().as_video_stream_profile() for x in (c, d)]
            cc, dc = calibration(cp), calibration(dp)
            ext = dp.get_extrinsic_to(cp)
            start_registration = time.monotonic()
            z = registration(
                raw_depth(d),
                float(d.get_depth_scale()),
                dc,
                cc,
                np.asarray(ext.rot).reshape(3, 3),
                np.asarray(ext.transform),
            )
            if not np.isfinite(z).any():
                continue
            msg = CompressedImage()
            msg.header.frame_id = "gemini305_" + args.serial + "_rgb_optical"
            msg.header.stamp.sec, msg.header.stamp.nanosec = divmod(
                last_rgb * 1000, 10**9
            )
            msg.format = "jpeg"
            msg.data = array("B", np.frombuffer(c.get_data(), np.uint8).tobytes())
            dm = Image()
            dm.header = msg.header
            dm.encoding = "32FC1"
            dm.height, dm.width = z.shape
            dm.step = dm.width * 4
            dm.data = array("B", z.astype("<f4", copy=False).tobytes())
            km = CameraInfo()
            km.header = msg.header
            km.width, km.height = cc["width"], cc["height"]
            km.distortion_model = "rational_polynomial"
            km.d = list(map(float, cc["coeff"]))
            km.k = [cc["fx"], 0.0, cc["cx"], 0.0, cc["fy"], cc["cy"], 0.0, 0.0, 1.0]
            info.publish(km)
            depth.publish(dm)
            rgb.publish(msg)
            published += 1
            if published == 1 or published % 100 == 0:
                node.get_logger().info(
                    f"Gemini pairs={published} cached_projection={registration.cached} "
                    f"processing_ms={(time.monotonic()-start_registration)*1000:.1f} "
                    f"exposure_age_ms={(time.time_ns()-last_rgb*1000)/1e6:.1f}"
                )
    finally:
        stopping.set()
        reader.join(1.5)
        pipe.stop()
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


if __name__ == "__main__":
    main()
