"""Recompute the archived depth projection from native Z16 and compare pixelwise."""

import argparse
import base64
import hashlib
import json
import sys
from pathlib import Path

import cv2
import numpy as np


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--capture-code", type=Path, required=True)
    parser.add_argument("--rgbd", type=Path, required=True)
    parser.add_argument("--wrist", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    sys.path.insert(0, str(args.capture_code.resolve()))
    from capture_rgbd import factory_align

    args.out.mkdir(parents=True, exist_ok=False)
    metrics = []
    with (args.out / "input.jsonl").open("w") as stream:
        for path in sorted(args.rgbd.glob("frame-*")):
            meta = json.loads((path / "capture.json").read_text())
            for file in ("rgb.jpg", "depth16.png", "depth_m.npy"):
                if (
                    hashlib.sha256((path / file).read_bytes()).hexdigest()
                    != meta["sha256"][file]
                ):
                    raise ValueError("frozen_input_hash_mismatch")
            z = factory_align(
                cv2.imread(str(path / "depth16.png"), -1),
                meta["mm_per_count"],
                meta["depth_intrinsics"],
                meta["rgb_intrinsics"],
                np.array(meta["depth_to_rgb"]["rotation"]),
                np.array(meta["depth_to_rgb"]["translation_mm"]),
            )
            frozen = np.load(path / "depth_m.npy", allow_pickle=False)
            err = float(np.nanmax(np.abs(frozen - z)))
            mask_agrees = np.array_equal(np.isfinite(frozen), np.isfinite(z))
            metrics.append(
                dict(
                    frame=meta["frame_key"],
                    valid_pixels=int(np.isfinite(z).sum()),
                    max_difference_m=err,
                    mask_agrees=mask_agrees,
                    registration=meta["registration"],
                )
            )
            if not mask_agrees or err > 0.001:
                raise ValueError("registration_regression")
            id_ = dict(
                camera_id="camera1",
                source_epoch=meta["source_epoch"],
                stream_id="gemini305",
                frame_id=meta["frame_key"],
            )
            ok, encoded = cv2.imencode(
                ".png", np.rint(np.nan_to_num(z) * 1000).astype(np.uint16)
            )
            if not ok:
                raise ValueError("depth_encode_failed")
            jpeg = (path / "rgb.jpg").read_bytes()
            row = dict(
                identity=id_,
                jpeg=base64.b64encode(jpeg).decode(),
                sha256=meta["sha256"]["rgb.jpg"],
                depth_key=id_,
                depth_png_mm=base64.b64encode(encoded).decode(),
                device=meta["serial"],
                intrinsics=meta["rgb_intrinsics"],
                origin="replay",
            )
            print(json.dumps(row), file=stream)
        if args.wrist:
            for p in sorted(args.wrist.glob("wide-*.jpg")):
                jpeg = p.read_bytes()
                id_ = dict(
                    camera_id="camera2",
                    source_epoch="archived-wide",
                    stream_id="wide",
                    frame_id=p.stem,
                )
                print(
                    json.dumps(
                        dict(
                            identity=id_,
                            jpeg=base64.b64encode(jpeg).decode(),
                            sha256=hashlib.sha256(jpeg).hexdigest(),
                            origin="replay",
                        )
                    ),
                    file=stream,
                )
    (args.out / "registration.json").write_text(json.dumps(metrics, indent=2))


if __name__ == "__main__":
    main()
