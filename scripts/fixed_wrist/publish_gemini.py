"""Publish factory-registered Gemini depth and native RGB with a common exposure key."""

from collections import deque
import argparse

import numpy as np
import pyorbbecsdk as ob
import rclpy
from rclpy.qos import qos_profile_sensor_data
from sensor_msgs.msg import CameraInfo, CompressedImage, Image

from capture_rgbd import calibration, factory_align, raw_depth, video_profiles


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
    pending_c, pending_d = deque(maxlen=4), deque(maxlen=4)
    last_rgb = last_depth = 0
    try:
        while rclpy.ok():
            g = pipe.wait_for_frames(500)
            if not g or not g.get_color_frame() or not g.get_depth_frame():
                continue
            pending_c.append(g.get_color_frame())
            pending_d.append(g.get_depth_frame())
            valid = [
                (abs(a.get_system_timestamp_us() - b.get_system_timestamp_us()), a, b)
                for a in pending_c
                for b in pending_d
                if a.get_system_timestamp_us() > last_rgb
                and b.get_system_timestamp_us() > last_depth
            ]
            if not valid:
                continue
            skew, c, d = min(valid, key=lambda item: item[0])
            if skew > 20000:
                continue
            last_rgb, last_depth = (
                c.get_system_timestamp_us(),
                d.get_system_timestamp_us(),
            )
            cp, dp = [x.get_stream_profile().as_video_stream_profile() for x in (c, d)]
            cc, dc = calibration(cp), calibration(dp)
            ext = dp.get_extrinsic_to(cp)
            z = factory_align(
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
            msg.data = np.frombuffer(c.get_data(), np.uint8).tobytes()
            dm = Image()
            dm.header = msg.header
            dm.encoding = "32FC1"
            dm.height, dm.width = z.shape
            dm.step = dm.width * 4
            dm.data = z.astype("<f4").tobytes()
            km = CameraInfo()
            km.header = msg.header
            km.width, km.height = cc["width"], cc["height"]
            km.distortion_model = "rational_polynomial"
            km.d = list(map(float, cc["coeff"]))
            km.k = [cc["fx"], 0.0, cc["cx"], 0.0, cc["fy"], cc["cy"], 0.0, 0.0, 1.0]
            info.publish(km)
            depth.publish(dm)
            rgb.publish(msg)
    finally:
        pipe.stop()
        node.destroy_node()
        rclpy.shutdown()


if __name__ == "__main__":
    main()
