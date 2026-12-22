"""One request's data from the active control provider. No historical observation store."""
from dataclasses import dataclass
import time
import copy

from .models import ObservationUnavailable
from .posterior import CAMERA_PORTS, JOINT_PORTS, project
from .skills import digest
from .target_refs import resolve_target


@dataclass
class LiveReading:
    snapshot: dict
    images: dict
    receipts: dict
    session: str
    generation: int
    policy: dict
    after_terminal: dict | None = None

    @property
    def assets(self):
        return {name: {"sha256": digest(raw), "size_bytes": len(raw), "mime_type": "image/jpeg"}
                for name, raw in self.images.items()}

    def as_dict(self):
        return dict(snapshot=self.snapshot, received_monotonic_ns=self.receipts, policy=self.policy,
                    session=self.session, generation=self.generation, after_terminal=self.after_terminal)


class LiveObservations:
    def __init__(self, source, clock=time.monotonic_ns):
        self.source = source
        self.clock = clock

    def read(self, policy=None, *, include_images=True):
        raw = self.source()
        if not raw or not raw.get("snapshot") or not raw.get("session"):
            raise ObservationUnavailable("control_observation_unavailable")
        sample = LiveReading(copy.deepcopy(raw["snapshot"]), {}, dict(raw["received_monotonic_ns"]),
                             raw["session"], raw["generation"], policy or {})
        if getattr(self, "decision_frames", None) is not None:
            from astrbot_ex.jetmax_language.binding import decorate
            decorate(sample, self.decision_frames, max_age_ms=self.fixed_wrist_age_ms)
        if not include_images:
            return sample
        for camera, jpeg in raw["images"].items():
            if camera not in CAMERA_PORTS:
                raise ObservationUnavailable("unknown_camera")
            port = CAMERA_PORTS[camera][0]
            if sample.snapshot["sources"][port].get("sensor_origin") != "real":
                continue
            self.check_source(sample, port)
            meta = sample.snapshot["cameras"][camera]["raw"]
            if not isinstance(jpeg, bytes) or meta.get("sha256") != digest(jpeg):
                raise ObservationUnavailable("image_metadata_mismatch")
            sample.images[camera] = jpeg
        return sample

    def check_source(self, reading, port, floor=0, max_age_ms=None):
        state = reading.snapshot["sources"].get(port, {})
        stamp = reading.receipts.get(port)
        if state.get("sensor_origin") != "real" or state.get("status") != "ok" or not state.get("source_epoch"):
            raise ObservationUnavailable("real_source_unavailable:" + port)
        if port in JOINT_PORTS and port != "joint_gripper":
            joint = reading.snapshot.get("joints", {}).get(JOINT_PORTS[port], {})
            feedback = joint.get("estimated_receipt_monotonic_ns")
            if (joint.get("feedback_valid") is not True or type(feedback) is not int
                    or type(stamp) is not int or feedback > stamp):
                raise ObservationUnavailable("joint_feedback_unavailable:" + port)
            stamp = feedback
        now = self.clock()
        if type(stamp) is not int or not floor <= stamp <= now:
            raise ObservationUnavailable("receipt_outside_fence:" + port)
        budget = max_age_ms.get(port) if isinstance(max_age_ms, dict) else max_age_ms
        for limit in (budget, state.get("fresh_limit_ms")):
            if limit is not None and (now - stamp) / 1e6 > limit:
                raise ObservationUnavailable("source_stale:" + port)

    def validate_current(self, reading, *, required_sources, max_age_ms=None, target_refs=()):
        current = self.read(include_images=False)
        if (reading.session, reading.generation) != (current.session, current.generation):
            raise ObservationUnavailable("control_generation_changed")
        for port in required_sources:
            for sample in (reading, current):
                self.check_source(sample, port, max_age_ms=max_age_ms)
            if reading.snapshot["sources"][port]["source_epoch"] != current.snapshot["sources"][port]["source_epoch"]:
                raise ObservationUnavailable("source_epoch_changed:" + port)
        for target in target_refs:
            args = dict(camera_id=target["camera_id"], source_epoch=target["source_epoch"])
            if target["camera_id"] == "camera1" and reading.snapshot.get("fixed_wrist"):
                original = resolve_target(reading.snapshot, target, **args)
                if original.get("role") == "target" and "number" in original and "center_m" in original:
                    from .pick_target import reidentify
                    from .models import StepProblem
                    try:
                        reidentify(reading, current, original)
                    except StepProblem as exc:
                        raise ObservationUnavailable(exc.reason) from exc
                    continue
            resolve_target(current.snapshot, target, **args)

    def after(self, original, event_id, done_ns, required):
        if not event_id or type(done_ns) is not int or done_ns < 0 or not required:
            raise ObservationUnavailable("missing_terminal_fence")
        sample = self.read(original.policy)
        if (original.session, original.generation) != (sample.session, sample.generation):
            raise ObservationUnavailable("terminal_generation_changed")
        statuses = {}
        for port, state in sample.snapshot["sources"].items():
            try:
                self.check_source(sample, port, done_ns)
                if state.get("source_epoch") != original.snapshot["sources"].get(port, {}).get("source_epoch"):
                    raise ObservationUnavailable("source_epoch_changed:" + port)
            except ObservationUnavailable as exc:
                statuses[port] = dict(eligible=False, reason=str(exc))
            else:
                statuses[port] = dict(eligible=True)
        eligible = [p for p in statuses if statuses[p]["eligible"]]
        for port in required:
            if port not in eligible:
                raise ObservationUnavailable(statuses.get(port, {}).get("reason", "missing_source:" + port))
        sample.snapshot, sample.images = project(sample.snapshot, sample.images, statuses)
        sample.receipts = {p:sample.receipts[p] for p in eligible}
        sample.after_terminal = dict(terminal_event_id=event_id, eligible_sources=eligible)
        return sample
