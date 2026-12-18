"""Assemble versioned Nano / workstation candidates from the two reviewed checkouts."""

import argparse
import hashlib
import json
import shutil
import tarfile
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from astrbot_ex.fixed_wrist import capture_cameras, frame_age_ms

IGNORE = shutil.ignore_patterns("__pycache__", ".pytest_cache", "*.pyc", "tests")


def assemble(args):
    driver_source = args.control / "ros2_ws/src"
    for name in ("jetmax_joint_interfaces", "jetmax_joint_nodes"):
        if ET.parse(driver_source / name / "package.xml").findtext("version") != "0.3.0":
            raise ValueError(f"expected {name} 0.3.0")
    dest = args.out
    dest.mkdir(parents=True, exist_ok=False)
    cfg = ROOT / "deploy/fixed_wrist"
    nano = dest / "nano"
    station = dest / "station"
    for role in (nano, station):
        shutil.copytree(ROOT / "astrbot_ex", role / "astrbot_ex", ignore=IGNORE)
        shutil.copytree(ROOT / "resources", role / "resources", ignore=IGNORE)
        shutil.copytree(cfg, role / "deploy/fixed_wrist")
        (role / "scripts/fixed_wrist").mkdir(parents=True)
    for name in ("nano_bridge", "publish_gemini", "gemini_registration", "capture_readonly", "probe_ex", "empty_route", "calibration_step", "arm_step_guard"):
        shutil.copy2(
            ROOT / f"scripts/fixed_wrist/{name}.py", nano / "scripts/fixed_wrist"
        )
    shutil.copy2(driver_source / "jetmax_joint_nodes/jetmax_joint_nodes/arm_progress.py",
                 nano / "scripts/fixed_wrist/arm_progress.py")
    for name in (
        "workstation",
        "empty_route",
        "fit_gripper_cad",
        "review_video",
        "calibrate",
        "checkerboard",
        "import_wrist",
        "archive_inputs",
    ):
        shutil.copy2(
            ROOT / f"scripts/fixed_wrist/{name}.py", station / "scripts/fixed_wrist"
        )
    for name in ("geometry", "source", "capture_rgbd"):
        (nano / "gemini").mkdir(exist_ok=True)
        shutil.copy2(args.capture_code / f"{name}.py", nano / "gemini")
    shutil.copy2(cfg / "start-capture", nano)
    requirements = (ROOT / "requirements.txt").read_text()
    (nano / "requirements.txt").write_text(requirements.rstrip() + "\nPillow>=9.2\nnumpy>=1.21\n")
    vision = args.control / "plugins/vision/jetmax_gemini_yolo"
    shutil.copy2(vision / "requirements.txt", nano / "requirements-vision.txt")
    shutil.copy2(vision / "ULTRALYTICS_LICENSE.txt", nano)
    shutil.copytree(ROOT / "dashboard", nano / "dashboard", ignore=IGNORE)
    data = nano / "data"
    profiles = data / "profiles/default"
    profiles.mkdir(parents=True)
    real = json.loads((cfg / "real.json").read_bytes())
    if hashlib.sha256((cfg / "driver.yaml").read_bytes()).hexdigest() != real["fixed_wrist"]["driver_config_sha256"]:
        raise ValueError("driver_config_hash_mismatch")
    limits = real["fixed_wrist"]["driver_limits"]
    for joint, bounds in limits.items():
        if joint == "gripper":
            span = bounds[1] - bounds[0]
            real["action_limits"]["jetmax_joint.gripper.set_angle.v1"] = {
                "target_deg": bounds, "delta_deg": [-span, span]}
        else:
            real["action_limits"][f"jetmax_joint.{joint}.move_raw.v1"] = {
                "target_raw": bounds, "duration_ms": [10, 14000]}
    (profiles / "jetmax_real.json").write_text(json.dumps(real, indent=2) + "\n")
    (profiles / "environments.json").write_text(
        json.dumps(dict(selected_mode="ros2", ros2=dict(domain_id=0)))
    )
    for rel in (
        "perception/worldstate",
        "control/jetmax_basic_actions",
        "control/jetmax_joint",
    ):
        shutil.copytree(
            args.control / "plugins" / rel, data / "plugins" / rel, ignore=IGNORE
        )
    world = data / "plugins/perception/worldstate"
    bindings = json.loads((world / "bindings.example.json").read_bytes())
    profile = json.loads((cfg / "real.json").read_bytes())["fixed_wrist"]
    for key, row in bindings.items():
        if key == "camera2" and key not in capture_cameras(profile):
            row["enabled"] = False
        elif key in ("camera", "camera2"):
            row["topic"] = profile[
                "base_rgb_topic" if key == "camera" else "wrist_rgb_topic"
            ]
        elif not key.startswith("joint_"):
            row["enabled"] = False
    (world / "config.json").write_text(
        json.dumps(dict(sensor_origin="real", ros2=dict(bindings=bindings)), indent=2)
    )
    basic = data / "plugins/control/jetmax_basic_actions"
    manifest = basic / "plugin.json"
    spec = json.loads(manifest.read_bytes())
    spec["observation_sources"]["fixed_wrist_targets"]["max_age_ms"] = frame_age_ms(profile)
    manifest.write_text(json.dumps(spec, indent=2) + "\n")
    ports = spec["ros2"]["ports"]
    basic_cfg = dict(
        enabled=True,
        sensor_origin="real",
        ros2=dict(bindings={p["id"]: dict(enabled=True) for p in ports}),
    )
    (nano / "deploy/fixed_wrist/basic.commissioned.json").write_text(
        json.dumps(basic_cfg, indent=2)
    )
    (basic / "config.json").write_text(json.dumps(basic_cfg, indent=2) + "\n")
    primitive = data / "plugins/control/jetmax_joint/config.json"
    joint_cfg = json.loads(primitive.read_bytes())
    # Commission only the actions in this calibrated package. The EX dispatcher
    # starts with all four resources locked until the administrator opens them.
    joint_cfg["joint_control"].update(enabled=True, limits=profile["driver_limits"])
    joint_ports = json.loads((primitive.parent / "plugin.json").read_bytes())["ros2"]["ports"]
    joint_cfg["ros2"]["bindings"] = {port["id"]: {"enabled": True} for port in joint_ports}
    primitive.write_text(json.dumps(joint_cfg, indent=2))
    # Files only. Building/source-switching the native driver is a separate commissioning stage.
    shutil.copytree(
        args.control / "ros2_ws/src/jetmax_joint_interfaces",
        nano / "driver-src/jetmax_joint_interfaces",
        ignore=IGNORE,
    )
    shutil.copytree(
        args.control / "ros2_ws/src/jetmax_joint_nodes",
        nano / "driver-src/jetmax_joint_nodes",
        ignore=IGNORE,
    )
    shutil.copy2(
        cfg / "driver.yaml",
        nano / "driver-src/jetmax_joint_nodes/config/fixed_wrist.yaml",
    )
    worker = "plugins/vision/astrbotex_embedded_yolo_vision_plugin/worker"
    shutil.copytree(ROOT / worker, station / worker, ignore=IGNORE)
    (station / "weights").mkdir()
    config = json.loads((cfg / "workstation.json").read_bytes())
    for head in ("general", "pads", "task"):
        spec = config[head]
        if spec["sha256"] != profile["model_hashes"][head]:
            raise ValueError("profile_weight_mismatch:" + head)
        p = args.weights / spec["file"]
        if not p.is_file():
            raise ValueError(f"missing {head} segmentation weights: {p}")
        if hashlib.sha256(p.read_bytes()).hexdigest() != spec["sha256"]:
            raise ValueError("weight_hash_mismatch:" + head)
        shutil.copy2(p, station / "weights")
    shutil.copytree(station / worker, nano / worker, ignore=IGNORE)
    shutil.copytree(station / "weights", nano / "weights")
    for role in (nano, station):
        lines = [
            hashlib.sha256(p.read_bytes()).hexdigest() + "  " + str(p.relative_to(role))
            for p in sorted(role.rglob("*"))
            if p.is_file()
        ]
        (role / "SHA256SUMS").write_text("\n".join(lines) + "\n")
        with tarfile.open(dest / (role.name + ".tar.gz"), "w:gz") as archive:
            for path in sorted(role.iterdir()):
                archive.add(path, arcname=path.name)
    archives = [dest / f"{role.name}.tar.gz" for role in (nano, station)]
    (dest / "SHA256SUMS").write_text("".join(
        f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}\n"
        for path in archives
    ))


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    for key in ("control", "capture-code", "weights", "out"):
        p.add_argument("--" + key, type=Path, required=True)
    assemble(p.parse_args())
