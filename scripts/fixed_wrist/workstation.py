"""Run the pinned segmentation heads locally on Nano frames or a frozen replay manifest."""

import argparse
import base64
import json
import uuid
from contextlib import ExitStack
from astrbot_ex.fixed_wrist.plan_link import StationPlans, serve
import shlex
import subprocess
import sys
from pathlib import Path

import cv2
import numpy as np

from astrbot_ex.fixed_wrist.station import observe, overlay

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(
    0, str(ROOT / "plugins/vision/astrbotex_embedded_yolo_vision_plugin/worker")
)
from fixed_wrist import StationDetector


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--config", type=Path, default=ROOT / "deploy/fixed_wrist/workstation.json"
    )
    parser.add_argument("--weights", type=Path, required=True)
    parser.add_argument("--profile", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--replay", type=Path)
    group.add_argument("--ssh", help="SSH config alias for Nano")
    parser.add_argument(
        "--remote-root", help="absolute path of the isolated Nano candidate"
    )
    parser.add_argument(
        "--frames", type=int, help="stop after recording this many frames"
    )
    args = parser.parse_args()
    if args.frames is not None and args.frames < 1:
        parser.error("--frames must be positive")
    if args.remote_root and not Path(args.remote_root).is_absolute():
        parser.error("--remote-root must be absolute")
    cfg = json.loads(args.config.read_text())
    cfg["weights_dir"] = args.weights
    profile = json.loads(args.profile.read_text())
    cfg["vision_mode"] = profile["fixed_wrist"].get("vision_mode", "dual_camera")
    cfg["max_frame_age_ms"] = profile["fixed_wrist"].get("max_frame_age_ms", 200)
    detector = StationDetector(cfg)
    args.output.mkdir(parents=True, exist_ok=False)
    plans = StationPlans(profile["fixed_wrist"])
    resources = ExitStack()
    peer = None
    try:
        if args.ssh:
            local_socket = resources.enter_context(serve(plans))
            remote_socket = "/tmp/fw-plan-" + uuid.uuid4().hex + ".sock"
            peer = subprocess.Popen(
                [
                    "ssh",
                    "-T",
                    "-o",
                    "BatchMode=yes",
                    "-o",
                    "ProxyCommand=none",
                    "-o",
                    "ExitOnForwardFailure=yes",
                    "-R",
                    remote_socket + ":" + local_socket,
                    "--",
                    args.ssh,
                    (
                        shlex.quote(args.remote_root + "/start-capture")
                        if args.remote_root
                        else "~/fixed-wrist-candidate/start-capture"
                    )
                    + " "
                    + shlex.quote(remote_socket)
                    + " "
                    + str(args.frames or 0),
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
            )
            stream = peer.stdout
        else:
            stream = args.replay.open("rb")
        with stream, (args.output / "measurements.jsonl").open("w") as log:
            for i, line in enumerate(stream):
                frame = json.loads(line)
                result = detector.detect(frame)
                measured = observe(frame, result, profile)
                if peer:
                    plans.remember(frame)
                    peer.stdin.write(
                        json.dumps(measured, allow_nan=False).encode() + b"\n"
                    )
                    peer.stdin.flush()
                image = cv2.imdecode(
                    np.frombuffer(base64.b64decode(frame["jpeg"]), np.uint8), 1
                )
                name = f"{i:06d}-{frame['identity']['camera_id']}"
                cv2.imwrite(
                    str(args.output / (name + ".jpg")),
                    overlay(image, result, measured, frame, profile),
                )
                (args.output / (name + ".json")).write_text(json.dumps(result))
                (args.output / (name + ".input.json")).write_bytes(line)
                print(
                    json.dumps(
                        dict(
                            frame=name,
                            result=measured,
                            inference_ms=result["elapsed_ms"],
                        )
                    ),
                    file=log,
                    flush=True,
                )
                if args.frames and i + 1 >= args.frames:
                    break
        if peer:
            peer.stdin.close()
            if peer.wait(timeout=12):
                raise RuntimeError("Nano capture disconnected")
    finally:
        resources.close()
        if peer and peer.poll() is None:
            peer.terminate()
            peer.wait()


if __name__ == "__main__":
    main()
