"""Frame-bound segmentation worker for the fixed-wrist station.

Receive newline-delimited requests over stdin (local pipe or SSH); stdout is replies only.
"""

import base64
import hashlib
import json
import sys
import time
import uuid
from collections import OrderedDict
from pathlib import Path

import cv2
import numpy as np
from ultralytics import YOLO

from packet_builder import normalized_detection
from color_features import dominant_color


def mask_iou(encoded, mask):
    other = cv2.imdecode(np.frombuffer(base64.b64decode(encoded), np.uint8), 0) > 0
    return np.count_nonzero(other & (mask > 0)) / max(1, np.count_nonzero(other | (mask > 0)))


def overlap(a, b):
    lo, hi = np.maximum(a[:2], b[:2]), np.minimum(a[2:], b[2:])
    area = float(np.prod(np.maximum(0, hi - lo)))
    return area / max(1, (a[2]-a[0])*(a[3]-a[1]) + (b[2]-b[0])*(b[3]-b[1]) - area)


class StationDetector:
    def __init__(self, config):
        self.cache = OrderedDict()
        self.previous = {}
        self.max_track_gap_ns = config.get("max_frame_age_ms", 1000) * 1_000_000
        self.device = config["device"]
        self.heads = []
        for name in ("general", "task", "pads"):
            if name == "general" and name not in config:
                continue
            spec = config[name]
            path = Path(config["weights_dir"]) / spec["file"]
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            if digest != spec["sha256"]:
                raise ValueError("weight_hash_mismatch:" + name)
            self.heads.append((name, YOLO(str(path)), digest, spec))

    def associate_target(self, identity, objects, captured_ns):
        # Short-term continuity only. Reuse a track only on a mutual unique match.
        stream = (identity["camera_id"], identity["source_epoch"], identity["stream_id"])
        stamp, previous = self.previous.get(stream, (0, {}))
        if not 0 < captured_ns - stamp <= self.max_track_gap_ns:
            previous = {}
        rows = [o for o in objects if o["role"] == "target"]
        matches = [[key for key, box in previous.items() if overlap(box, row["bbox_xyxy"]) >= .35]
                   for row in rows]
        current = {}
        for index, (row, keys) in enumerate(zip(rows, matches), 1):
            key = (keys[0] if len(keys) == 1 and sum(keys[0] in m for m in matches) == 1
                   else uuid.uuid4().hex)
            row.update(number=index, track_id=key)
            row["target_ref"]["object_id"] = key
            current[key] = row["bbox_xyxy"]
        self.previous = {k: v for k, v in self.previous.items() if k[0] != stream[0]}
        self.previous[stream] = captured_ns, current

    def detect(self, request):
        identity = request["identity"]
        camera = identity["camera_id"]
        if camera not in ("camera1", "camera2") or not all(
            identity.get(k) for k in ("source_epoch", "stream_id", "frame_id")
        ):
            raise ValueError("missing_capture_identity")
        jpeg = base64.b64decode(request["jpeg"], validate=True)
        image_hash = hashlib.sha256(jpeg).hexdigest()
        if image_hash != request["sha256"]:
            raise ValueError("frame_hash_mismatch")
        key = (
            camera,
            identity["source_epoch"],
            identity["stream_id"],
            identity["frame_id"],
        )
        if key in self.cache:
            cached = self.cache[key]
            if cached["sha256"] != image_hash:
                raise ValueError("frame_identity_reused")
            return cached
        frame = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
        if frame is None:
            raise ValueError("invalid_jpeg")
        h, w = frame.shape[:2]
        objects, versions = [], {}
        start = time.monotonic_ns()
        for head, model, version, spec in self.heads:
            versions[head] = version
            result = model.predict(
                frame,
                device=self.device,
                conf=spec["conf"],
                iou=spec["iou"],
                imgsz=spec["imgsz"],
                rect=True,
                retina_masks=True,
                verbose=False,
            )[0]
            if result.masks is None:
                continue
            for index, (box, mask) in enumerate(
                zip(result.boxes, result.masks.data.cpu().numpy())
            ):
                label = result.names[int(box.cls.item())]
                if head == "pads" and label not in spec["classes"]:
                    continue
                if mask.shape != (h, w):
                    raise ValueError("mask_resolution_mismatch")
                pixels = np.asarray(mask > 0.5, np.uint8)
                ok, png = cv2.imencode(".png", pixels)
                if not ok:
                    raise ValueError("mask_encode_failed")
                row = normalized_detection(
                    frame_id=0,
                    class_name=label,
                    confidence=box.conf.item(),
                    bbox_xyxy=box.xyxy[0].int().tolist(),
                    image_width=w,
                )
                obj = f"{head}-{index}"
                row.update(
                    track_id=obj,
                    target_ref=dict(identity, object_id=obj),
                    mask_png=base64.b64encode(png).decode("ascii"),
                )
                row.update(role="pad" if head == "pads" else "target", model=head,
                           color=dominant_color(frame, pixels))
                # Keep both hypotheses for the same segmented item, never fuse by class alone.
                if head == "task":
                    duplicate = next((o for o in objects if o["model"] == "general"
                                      and overlap(o["bbox_xyxy"], row["bbox_xyxy"]) >= .70
                                      and mask_iou(o["mask_png"], pixels) >= .65), None)
                    if duplicate is not None:
                        duplicate.setdefault("alternatives", []).append(
                            dict(model=head, class_name=label, confidence=row["confidence"]))
                        continue
                objects.append(row)
        self.associate_target(identity, objects, request.get("captured_ns", time.monotonic_ns()))
        reply = dict(
            identity=identity,
            sha256=image_hash,
            width=w,
            height=h,
            models=versions,
            elapsed_ms=(time.monotonic_ns() - start) / 1e6,
            objects=objects,
        )
        self.cache[key] = reply
        if len(self.cache) > 8:
            self.cache.popitem(last=False)
        return reply


def serve(config):
    detector = StationDetector(config)
    for line in sys.stdin.buffer:
        try:
            reply = {"result": detector.detect(json.loads(line))}
        except (ValueError, KeyError, TypeError, RuntimeError, cv2.error) as exc:
            reply = {"error": str(exc)}
        print(json.dumps(reply, separators=(",", ":"), allow_nan=False), flush=True)
    return 0
