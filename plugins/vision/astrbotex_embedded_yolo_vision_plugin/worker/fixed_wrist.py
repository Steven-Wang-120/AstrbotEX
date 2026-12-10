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


class StationDetector:
    def __init__(self, config):
        self.cache = OrderedDict()
        self.single_camera = config.get("vision_mode") == "gemini_only"
        self.previous_target = None
        self.max_track_gap_ns = config.get("max_frame_age_ms", 1000) * 1_000_000
        self.device = config["device"]
        self.heads = []
        for name in ("task", "pads"):
            spec = config[name]
            path = Path(config["weights_dir"]) / spec["file"]
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            if digest != spec["sha256"]:
                raise ValueError("weight_hash_mismatch:" + name)
            self.heads.append((name, YOLO(str(path)), digest, spec))

    def associate_target(self, identity, objects, captured_ns):
        # Detection indices are local to one image. Only continue an unambiguous
        # track across overlapping boxes in the same optical stream.
        targets = [o for o in objects if o["class_name"] in ("cube", "sim_block")]
        previous, self.previous_target = self.previous_target, None
        if len(targets) != 1:
            return
        row = targets[0]
        box = np.asarray(row["bbox_xyxy"], dtype=float)
        stream = (identity["source_epoch"], identity["stream_id"], row["class_name"])
        key = uuid.uuid4().hex
        if (previous is not None and previous[0] == stream
                and 0 < captured_ns - previous[3] <= self.max_track_gap_ns):
            old = previous[1]
            overlap = np.maximum(0, np.minimum(box[2:], old[2:]) - np.maximum(box[:2], old[:2]))
            intersection = float(np.prod(overlap))
            union = np.prod(box[2:] - box[:2]) + np.prod(old[2:] - old[:2]) - intersection
            if union > 0 and intersection / union >= 0.25:
                key = previous[2]
        self.previous_target = stream, box, key, captured_ns
        row["track_id"] = key
        row["target_ref"]["object_id"] = key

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
                if label not in spec["classes"]:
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
                objects.append(row)
        if self.single_camera and camera == "camera1":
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
