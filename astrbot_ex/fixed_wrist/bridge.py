"""Nano-owned capture/result matching and atomic current observation publication."""

import base64
import copy
import hashlib
import json
import os
import time
from pathlib import Path

from astrbot_ex.jetmax_language.posterior import CAMERA_PORTS

from . import capture_cameras, frame_age_ms


def boot_id():
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def accept(directory, frame, reply):
    # The original timestamps, hardware binding and bytes are held on the Nano.
    if (
        reply["identity"] != frame["identity"]
        or reply["sha256"] != frame["sha256"]
        or frame["origin"] != "nano"
        or frame["boot"] != boot_id()
    ):
        raise ValueError("capture_mismatch")
    raw = base64.b64decode(frame["jpeg"], validate=True)
    if hashlib.sha256(raw).hexdigest() != frame["sha256"]:
        raise ValueError("capture_mismatch")
    key = frame["identity"]["camera_id"]
    if key not in CAMERA_PORTS:
        raise ValueError("unknown_camera")
    row = dict(
        reply,
        captured_ns=frame["captured_ns"],
        planner_socket=frame.get("planner_socket"),
        raw=frame.get("raw"),
        driver=frame.get("driver"),
        exposure_pwm_deg=frame.get("exposure_pwm_deg"),
        exposure_pwm_unwritten=frame.get("exposure_pwm_unwritten") is True,
        boot=frame["boot"],
        jpeg=frame["jpeg"],
        received_ns=time.monotonic_ns(),
        validated_exposure=frame.get("validated_exposure") is True,
    )
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    dest = directory / (key + ".json")
    tmp = dest.with_suffix(".tmp")
    tmp.write_text(json.dumps(row, allow_nan=False))
    os.replace(tmp, dest)
    return row


class ReadingSource:
    def __init__(self, directory, profile=None):
        self.profile = profile or {}
        self.cameras = capture_cameras(self.profile)
        self.max_age_ms = frame_age_ms(profile or {})
        self.directory = Path(directory)
        self.boot = boot_id()

    def merge(self, world):
        if not world:
            return world
        world = copy.deepcopy(world)
        rows = {}
        for camera, (rgb, detect, _) in CAMERA_PORTS.items():
            world["images"].pop(camera, None)
            snap = world["snapshot"]
            snap["cameras"][camera] = dict(camera_id=camera, objects=[])
            for port in (rgb, detect):
                snap["sources"][port] = dict(status="missing", sensor_origin="real")
                world["received_monotonic_ns"].pop(port, None)
            if camera not in self.cameras:
                for port in (rgb, detect):
                    snap["sources"][port]["status"] = "disabled_by_profile"
                continue
            try:
                row = json.loads((self.directory / (camera + ".json")).read_text())
            except FileNotFoundError:
                continue
            now = time.monotonic_ns()
            ident = row["identity"]
            if (
                ident["camera_id"] != camera
                or row["boot"] != self.boot
                or not 0 <= now - row["captured_ns"] <= self.max_age_ms * 1_000_000
                or not row["captured_ns"] <= row["received_ns"] <= now
            ):
                continue
            jpeg = base64.b64decode(row.pop("jpeg"), validate=True)
            if hashlib.sha256(jpeg).hexdigest() != row["sha256"]:
                raise ValueError("image_metadata_mismatch")
            if camera == "camera2" and self.profile.get("vision_mode") == "auto":
                primary = rows.get("camera1", {})
                skew = self.profile.get("max_camera_skew_ms")
                if (not skew or row.get("reasons") or not row.get("auxiliary")
                        or row.get("models") != primary.get("models")
                        or not self.profile.get("wrist_intrinsics") or not self.profile.get("T_tcp_wrist")
                        or not row.get("validated_exposure") or row.get("driver") != primary.get("driver")
                        or row.get("profile_hash") != primary.get("profile_hash")
                        or abs(row["captured_ns"] - primary.get("captured_ns", 0)) > skew * 1e6):
                    continue
            objects = row["objects"]
            for obj in objects:
                if (
                    obj["target_ref"] == row.get("target_ref")
                    and "center_camera_m" in row
                ):
                    x, y, z = row["center_camera_m"]
                    obj["camera_position_m"] = dict(x_m=x, y_m=y, z_m=z, valid=True)
                if obj["class_name"] in ("cube", "sim_block") and "number" not in obj:
                    obj["label"] = "方块"
            snap["cameras"][camera] = dict(
                ident,
                objects=objects,
                raw=dict(
                    available=True,
                    pairing="paired",
                    sha256=row["sha256"],
                    frame_id=ident["frame_id"],
                ),
            )
            for port in (rgb, detect):
                snap["sources"][port] = dict(
                    status="ok",
                    sensor_origin="real",
                    source_epoch=ident["source_epoch"],
                    fresh_limit_ms=self.max_age_ms,
                )
                world["received_monotonic_ns"][port] = row["captured_ns"]
            world["images"][camera] = jpeg
            rows[camera] = row
        base = rows.get("camera1", {})
        wrist = rows.get("camera2", {})
        cond = world["snapshot"].setdefault("conditions", {})
        for key in (
            "same_target_aligned",
            "validated_lift_path",
            "validated_release_path",
            "held_object_evidence",
        ):
            cond.pop(key, None)
        if (
            base.get("validated_exposure")
            and base.get("driver")
            and (len(self.cameras) == 1 or (
                wrist.get("validated_exposure")
                and base["profile_hash"] == wrist["profile_hash"]
                and base["driver"] == wrist["driver"]
            ))
        ):
            evidence = {"source": "yolo_json", "frame": base["identity"], "value": True}
            if base.get("lift_path_checked") is True:
                cond["validated_lift_path"] = evidence
            if base.get("release_path_checked") is True:
                cond["validated_release_path"] = evidence
            if wrist.get("aligned") is True and base.get("target_ref"):
                cond["same_target_aligned"] = {
                    **evidence,
                    "source": "yolo2_json",
                    "frame": wrist["identity"],
                }
            if len(self.cameras) == 1 and base.get("alignment_checked") and base.get("target_ref"):
                cond["same_target_aligned"] = evidence
            if base.get("above_support") and (len(self.cameras) == 1 or wrist.get("held_gap")):
                cond["held_object_evidence"] = evidence
        world["snapshot"]["fixed_wrist"] = rows
        return world
