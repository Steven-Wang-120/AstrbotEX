"""Project a terminal observation using only sources that crossed its receive fence."""

CAMERA_PORTS = {"camera1": ("camera", "yolo_json", "yolo_jpg"),
                "camera2": ("camera2", "yolo2_json", "yolo2_jpg")}
JOINT_PORTS = {"joint_base": "arm_base", "joint_shoulder": "arm_shoulder",
               "joint_elbow": "arm_elbow", "joint_gripper": "gripper"}


def project(snapshot, images, statuses):
    allowed = {port for port, result in statuses.items() if result["eligible"]}
    cameras, selected_images = {}, {}
    for camera_id, (raw, detection, annotation) in CAMERA_PORTS.items():
        original = (snapshot.get("cameras") or {}).get(camera_id, {})
        camera = dict(camera_id=camera_id, raw_port=raw, detection_port=detection,
                      annotation_port=annotation)
        if detection in allowed:
            for key in ("source_epoch", "frame_id", "stream_id", "objects"):
                if key in original:
                    camera[key] = original[key]
        else:
            camera.update(objects=[], source_epoch=None)
        for key, port in (("raw", raw), ("annotated", annotation)):
            if port in allowed and key in original:
                camera[key] = dict(original[key])
                if detection not in allowed:
                    camera[key]["pairing"] = "unpaired"
            else:
                camera[key] = dict(available=False, reason="no_posterior_evidence", pairing="unpaired")
        if raw in allowed and camera_id in images:
            selected_images[camera_id] = images[camera_id]
        cameras[camera_id] = camera

    joints = {name: snapshot["joints"][name] for port, name in JOINT_PORTS.items()
              if port in allowed and name in (snapshot.get("joints") or {})}
    sources = {port: (snapshot["sources"][port] if port in allowed
                     else {"status": "missing", "error": info["reason"]})
               for port, info in statuses.items() if port in (snapshot.get("sources") or {})}
    chassis = snapshot.get("chassis") or {}
    nav = snapshot.get("navigation") or {}
    clock = snapshot.get("clock") or {}
    result = dict(cameras=cameras, joints=joints, sources=sources,
                  stale_sources=sorted(port for port in statuses if port not in allowed),
                  chassis={"odom": chassis.get("odom") if "odom" in allowed else None,
                           "chassis_odom_fresh": "odom" in allowed and bool(chassis.get("chassis_odom_fresh")),
                           "base_model": chassis.get("base_model")},
                  navigation={"nav2_active": nav.get("nav2_active") if "nav2_active" in allowed else None,
                              "slam_tracking_ok": nav.get("slam_tracking_ok") if "slam_tracking" in allowed else None},
                  clock={"use_sim_time": clock.get("use_sim_time"),
                         "freshness_clock": clock.get("freshness_clock"),
                         "sim_time_ns": clock.get("sim_time_ns") if "clock" in allowed else None})
    for key in ("schema_version", "snapshot_id", "generated_monotonic_ns"):
        if key in snapshot:
            result[key] = snapshot[key]
    if set(JOINT_PORTS) <= allowed:
        for key in ("all_joints_idle", "in_flight_commands", "max_joint_skew_ms", "joint_skew_basis"):
            if key in snapshot:
                result[key] = snapshot[key]
    return result, selected_images
