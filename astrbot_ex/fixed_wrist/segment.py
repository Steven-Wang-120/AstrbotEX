"""Pin the Nano frames used by one native segment to its running EX parent."""

from copy import deepcopy
import time

import numpy as np

from . import active_cameras, frame_age_ms


class SegmentObservations:
    def __init__(self, observations, initial, record, profile=None):
        self.cameras = active_cameras(profile or {})
        self.max_age_ms = frame_age_ms(profile or {})
        self.dynamic = (profile or {}).get("target_geometry") == "rgbd"
        self.source = observations
        self.initial = deepcopy(initial.snapshot["fixed_wrist"])
        self.session = (initial.session, initial.generation)
        self.record = record
        self.latest = None

    def check_source(self, *args, **kwargs):
        return self.source.check_source(*args, **kwargs)

    def read(self):
        current = self.source.read(include_images=False)
        self.latest = None
        if self.session != (current.session, current.generation):
            return current
        rows = current.snapshot.get("fixed_wrist", {})
        stamps, keys = [], []
        for camera in self.cameras:
            row = rows.get(camera)
            first = self.initial[camera]
            if not row or not row["validated_exposure"] or not row["driver"]:
                return current
            if any(
                row.get(k) != first.get(k) for k in ("driver", "profile_hash", "models")
            ):
                return current
            if any(
                row["identity"][k] != first["identity"][k]
                for k in ("camera_id", "source_epoch", "stream_id")
            ):
                return current
            stamps.append(row["captured_ns"])
            keys.append(deepcopy(row["identity"]))
        anchor = np.asarray(self.initial["camera1"].get("surface_m"), dtype=float)
        point = np.asarray(rows["camera1"].get("surface_m"), dtype=float)
        if self.dynamic or (
            anchor.shape == point.shape == (3,)
            and np.linalg.norm(point[:2] - anchor[:2]) <= 0.035
        ):
            self.latest = (keys, min(stamps))
        return current

    def pin(self, port, rows):
        if not self.latest or self.latest[0] != [row["identity"] for row in rows]:
            raise ValueError("segment_frame_changed")
        stamp = self.latest[1]
        if not 0 <= time.monotonic_ns() - stamp <= self.max_age_ms * 1_000_000:
            raise ValueError("stale_frame")
        self.record(port, stamp)
        self.latest = None
