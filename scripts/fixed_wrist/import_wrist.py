"""Import an observed ROS camera stream after verifying its physical device mapping."""

import argparse
import base64
import hashlib
import json
from pathlib import Path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("capture", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("--source", required=True)
    parser.add_argument("--profile", type=Path, required=True)
    args = parser.parse_args()
    profile = json.loads(args.profile.read_text())["fixed_wrist"]
    data = (args.capture / "observations.jsonl").read_bytes()
    epoch = hashlib.sha256(data).hexdigest()
    with args.out.open("x") as out:
        for line in data.splitlines():
            row = json.loads(line)
            if row["source"] != args.source:
                continue
            jpeg = (args.capture / row["file"]).read_bytes()
            if (
                hashlib.sha256(jpeg).hexdigest() != row["sha256"]
                or row["frame_id"] != profile["wrist_header_frame"]
            ):
                raise ValueError("wrist_image_identity_mismatch")
            ident = dict(
                camera_id="camera2",
                source_epoch=epoch,
                stream_id=row["frame_id"],
                frame_id=str(row["header_ns"]),
            )
            print(
                json.dumps(
                    dict(
                        identity=ident,
                        origin="replay",
                        device=profile["wrist_device"],
                        sha256=row["sha256"],
                        header_ns=row["header_ns"],
                        received_ns=row["received_monotonic_ns"],
                        jpeg=base64.b64encode(jpeg).decode(),
                    )
                ),
                file=out,
            )


if __name__ == "__main__":
    main()
