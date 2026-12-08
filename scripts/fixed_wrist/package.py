"""Assemble versioned Nano / workstation candidates from the two reviewed checkouts."""

import argparse
import hashlib
import json
import shutil
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
IGNORE = shutil.ignore_patterns("__pycache__", ".pytest_cache", "*.pyc", "tests")


def assemble(args):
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
    for name in ("nano_bridge", "publish_gemini", "capture_readonly", "probe_ex"):
        shutil.copy2(
            ROOT / f"scripts/fixed_wrist/{name}.py", nano / "scripts/fixed_wrist"
        )
    for name in (
        "workstation",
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
    shutil.copy2(ROOT / "requirements.txt", nano)
    data = nano / "data"
    profiles = data / "profiles/default"
    profiles.mkdir(parents=True)
    shutil.copy2(cfg / "real.json", profiles / "jetmax_real.json")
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
        if key in ("camera", "camera2"):
            row["topic"] = profile[
                "base_rgb_topic" if key == "camera" else "wrist_rgb_topic"
            ]
        elif not key.startswith("joint_"):
            row["enabled"] = False
    (world / "config.json").write_text(
        json.dumps(dict(sensor_origin="real", ros2=dict(bindings=bindings)), indent=2)
    )
    basic = data / "plugins/control/jetmax_basic_actions"
    ports = json.loads((basic / "plugin.json").read_bytes())["ros2"]["ports"]
    basic_cfg = dict(
        enabled=True,
        sensor_origin="real",
        ros2=dict(bindings={p["id"]: dict(enabled=True) for p in ports}),
    )
    (nano / "deploy/fixed_wrist/basic.commissioned.json").write_text(
        json.dumps(basic_cfg, indent=2)
    )
    primitive = data / "plugins/control/jetmax_joint/config.json"
    joint_cfg = json.loads(primitive.read_bytes())
    joint_cfg["joint_control"]["limits"] = profile["driver_limits"]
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
    for head in ("pads", "task"):
        spec = config[head]
        p = args.weights / spec["file"]
        if hashlib.sha256(p.read_bytes()).hexdigest() != spec["sha256"]:
            raise ValueError("weight_hash_mismatch:" + head)
        shutil.copy2(p, station / "weights")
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


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    for key in ("control", "capture-code", "weights", "out"):
        p.add_argument("--" + key, type=Path, required=True)
    assemble(p.parse_args())
