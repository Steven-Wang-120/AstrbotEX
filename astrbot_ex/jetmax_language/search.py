"""B07 owner interface for one approved search. All timestamps use EX monotonic time."""
import asyncio
from dataclasses import dataclass
import io
import math
import time

from PIL import Image

from astrbot_ex.jetmax_language.skills import wire_ref
from astrbot_ex.jetmax_language.viewpoints import CURRENT, policy_reference_valid, viewpoint_ids
from .models import ObservationUnavailable
from .skills import digest
from .target_refs import resolve_target


@dataclass(frozen=True)
class SearchFrame:
    """One RGB frame, its same-frame detections, and measured viewpoint."""
    camera_id: str
    stream_id: str
    frame_id: object
    source_epoch: str
    detection_epoch: str
    origin: str
    received_ns: int
    detection_ns: int
    measured_ns: int
    joints: dict
    jpeg: bytes
    matches: tuple
    execution_ref: str | None = None
    step_ref: str | None = None
    joint_source_epoch: str | None = None

    @classmethod
    def from_reading(cls, reading, execution_ref, step_ref, *, camera_id="camera1", match):
        """Read paired B04 detections, original RGB, and actual base-joint readback from one reading."""
        data = reading.as_dict()
        snap = data["snapshot"]
        camera = snap.get("cameras", {}).get(camera_id, {})
        raw = camera.get("raw", {})
        asset = reading.assets.get(camera_id) or {}
        if (raw.get("pairing") != "paired" or not raw.get("available") or not raw.get("sha256")
                or raw["sha256"] != asset.get("sha256") or raw.get("frame_id") != camera.get("frame_id")
                or raw.get("stream_id") != camera.get("stream_id")):
            raise ObservationUnavailable("unpaired_or_missing_rgb")
        if camera.get("detections_complete") is not True:
            raise ObservationUnavailable("incomplete_detection_set")
        rp, dp = camera["raw_port"], camera["detection_port"]
        sources = snap["sources"]
        if (sources[rp].get("status") != "ok" or sources[dp].get("status") != "ok"
                or sources[rp].get("sensor_origin") != sources[dp].get("sensor_origin")
                or sources[rp].get("source_epoch") != raw.get("source_epoch")
                or sources[dp].get("source_epoch") != camera.get("source_epoch")):
            raise ObservationUnavailable("invalid_visual_source")
        joint = snap.get("joints", {}).get("arm_base") or {}
        position = joint.get("position_raw") or {}
        measured_ns = joint.get("estimated_receipt_monotonic_ns")
        if ((sources.get("joint_base") or {}).get("status") != "ok"
                or joint.get("sensor_origin") != sources[rp].get("sensor_origin") or joint.get("abi_status") != "fields_valid"
                or joint.get("feedback_valid") is not True or joint.get("source_feedback_valid") is not True
                or not wire_ref(joint.get("source_epoch"))
                or sources["joint_base"].get("source_epoch") != joint["source_epoch"]
                or position.get("state") != "measured" or position.get("unit") != "raw"
                or type(position.get("value")) is not int or type(measured_ns) is not int):
            raise ObservationUnavailable("missing_measured_base_pose")
        joints = {"arm_base": {"value": position["value"], "unit": "raw"}}
        matches = []
        for obj in camera["objects"]:
            selected = match(obj)
            if type(selected) is not bool:
                raise ObservationUnavailable("detection_inconclusive")
            if selected:
                ref = obj["target_ref"]
                resolve_target(snap, ref, camera_id=camera_id, source_epoch=camera["source_epoch"])
                matches.append(ref)
        jpeg = reading.images[camera_id]
        if digest(jpeg) != asset["sha256"]:
            raise ObservationUnavailable("asset_hash_mismatch")
        times = data["received_monotonic_ns"]
        return cls(camera_id, raw["stream_id"], raw["frame_id"], raw["source_epoch"],
                   camera["source_epoch"], sources[rp]["sensor_origin"], times[rp], times[dp],
                   measured_ns, joints, jpeg, tuple(matches), execution_ref, step_ref, joint["source_epoch"])

    def evidence(self, view, stopped_ns, now_ns, *, camera, origin):
        if self.camera_id != camera or self.origin != origin:
            raise ValueError("search_source_mismatch")
        if not all(wire_ref(v) for v in (self.stream_id, self.source_epoch, self.detection_epoch)):
            raise ValueError("missing_frame_identity")
        if not (wire_ref(self.frame_id) or type(self.frame_id) is int and self.frame_id >= 0):
            raise ValueError("missing_frame_identity")
        receipts = (self.received_ns, self.detection_ns, self.measured_ns)
        if (type(stopped_ns) is not int or stopped_ns < 0 or
                any(type(t) is not int or not stopped_ns <= t <= now_ns for t in receipts)):
            raise ValueError("pre_settle_or_invalid_sample")
        if (origin == "real" or self.joint_source_epoch is not None) and not wire_ref(self.joint_source_epoch):
            raise ValueError("missing_pose_source_epoch")
        if not isinstance(self.joints, dict) or not 1 <= len(self.joints) <= 16:
            raise ValueError("missing_measured_pose")
        for name, sample in self.joints.items():
            if (not wire_ref(name) or not isinstance(sample, dict) or set(sample) != {"value", "unit"}
                    or sample["unit"] not in ("raw", "rad", "deg", "pwm_deg")
                    or type(sample["value"]) not in (float, int) or not math.isfinite(sample["value"])):
                raise ValueError("invalid_measured_pose")
        if not isinstance(self.jpeg, bytes) or not 0 < len(self.jpeg) <= 2 * 1024 * 1024:
            raise ValueError("missing_or_oversize_jpeg")
        try:
            with Image.open(io.BytesIO(self.jpeg)) as image:
                if image.format != "JPEG" or image.mode != "RGB" or image.width * image.height > 16000000:
                    raise ValueError("invalid_rgb_jpeg")
                image.load()
        except (OSError, Image.DecompressionBombError) as exc:
            raise ValueError("invalid_rgb_jpeg") from exc
        identity = dict(camera_id=camera, source_epoch=self.detection_epoch,
                        stream_id=self.stream_id, frame_id=self.frame_id)
        if not isinstance(self.matches, (tuple, list)):
            raise ValueError("missing_detection")
        seen = set()
        for ref in self.matches:
            if (not isinstance(ref, dict) or set(ref) != {*identity, "object_id"}
                    or any(ref[key] != value for key, value in identity.items())
                    or not (wire_ref(ref["object_id"]) or type(ref["object_id"]) is int)
                    or ref["object_id"] in seen):
                raise ValueError("invalid_target_ref")
            seen.add(ref["object_id"])
        return dict(viewpoint_id=view, measured_joints=self.joints, settled_monotonic_ns=stopped_ns,
                    received_monotonic_ns=self.received_ns, detection_monotonic_ns=self.detection_ns,
                    measured_monotonic_ns=self.measured_ns, camera_id=camera, stream_id=self.stream_id,
                    frame_id=self.frame_id, source_epoch=self.source_epoch, detection_epoch=self.detection_epoch,
                    sensor_origin=origin, joint_source_epoch=self.joint_source_epoch,
                    asset_sha256=digest(self.jpeg),
                    mime_type="image/jpeg", size_bytes=len(self.jpeg))


async def run_search(archive, scope, execution_ref, step_ref, *, catalog, params, group, owner,
                     authorize_move=None, monotonic_ns=time.monotonic_ns):
    """Call B07's async settle(view, move=...) and capture(view, camera, query, stopped_ns).

    The current pose requires a stop observation too. The owner is responsible for its
    motion/stop protocol and must propagate cancellation to its own operations.
    """
    action = "jetmax_basic_actions.search.v1"
    catalog.validate(action, params)
    profile = catalog.profile or {}
    if profile.get("vision_annotations_ready") is not True:
        raise ValueError("vision_annotations_pending")
    sequence = viewpoint_ids(profile, params["scan_viewpoints_ref"])
    if group == "A" and not policy_reference_valid(profile, "search.viewpoint_sequence", params):
        raise ValueError("search_policy_sequence_mismatch")
    origin = profile.get("sensor_origin")
    camera = profile.get("search", {}).get("camera_id", "camera1")
    bounds = profile.get("action_limits", {}).get(action, {}).get("max_duration_ms")
    if (origin != "real" or camera not in ("camera1", "camera2")
            or not isinstance(bounds, list) or len(bounds) != 2
            or not bounds[0] <= params["max_duration_ms"] <= bounds[1]):
        raise ValueError("invalid_search_profile")
    config = dict(group=group, params=params, versions=catalog.versions, sequence=list(sequence),
                  sensor_origin=origin, camera_id=camera)
    if not archive.begin(scope, execution_ref, step_ref, config):
        return archive.step(scope, execution_ref, step_ref)
    deadline = monotonic_ns() + params["max_duration_ms"] * 1_000_000

    async def before_deadline(fn, *args, **kwargs):
        remaining = (deadline - monotonic_ns()) / 1e9
        if remaining <= 0:
            raise TimeoutError
        return await asyncio.wait_for(fn(*args, **kwargs), remaining)

    try:
        for view in sequence:
            if origin == "real" and view != CURRENT:
                if (not catalog.actions[action]["manifest_verified"] or authorize_move is None
                        or authorize_move() is not True):
                    raise ValueError("real_motion_not_authorized")
            stopped = await before_deadline(owner.settle, view, move=view != CURRENT)
            frame = await before_deadline(owner.capture, view, camera, params["target_query"], stopped)
            if not isinstance(frame, SearchFrame):
                raise ValueError("missing_frame")
            if (frame.execution_ref, frame.step_ref) != (execution_ref, step_ref):
                raise ValueError("reading_scope_mismatch")
            record = frame.evidence(view, stopped, monotonic_ns(), camera=camera, origin=origin)
            if monotonic_ns() >= deadline:
                raise TimeoutError
            if archive.append(scope, execution_ref, step_ref, record, frame.jpeg, frame.matches):
                break
    except asyncio.CancelledError:
        archive.interrupt(scope, execution_ref, step_ref, "cancelled")
        raise
    except (asyncio.TimeoutError, TimeoutError):
        archive.interrupt(scope, execution_ref, step_ref, "timeout")
    except (ValueError, ObservationUnavailable) as exc:
        archive.interrupt(scope, execution_ref, step_ref, str(exc)[:160] or "observation_unavailable")
    except Exception as exc:
        archive.interrupt(scope, execution_ref, step_ref, "owner_or_capture_failed:" + type(exc).__name__)
    return archive.step(scope, execution_ref, step_ref)
