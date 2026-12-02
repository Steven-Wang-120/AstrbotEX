"""Resolve target references only against the requested camera and source epoch."""
from .models import ObservationUnavailable


def make_target_ref(camera_id, source_epoch, object_id, *, stream_id=None, frame_id=None):
    if camera_id not in ("camera1", "camera2") or source_epoch is None or object_id is None:
        raise ValueError("invalid_target_identity")
    return dict(camera_id=camera_id, source_epoch=source_epoch, stream_id=stream_id,
                frame_id=frame_id, object_id=object_id)


def resolve_target(snapshot, target_ref, *, camera_id, source_epoch):
    """No label matching, cross-camera re-identification, or fallback to another epoch."""
    camera = snapshot.get("cameras", {}).get(camera_id, {})
    if (not isinstance(target_ref, dict) or target_ref.get("camera_id") != camera_id
            or not isinstance(source_epoch, str) or not source_epoch
            or target_ref.get("source_epoch") != source_epoch or camera.get("source_epoch") != source_epoch):
        raise ObservationUnavailable("target_epoch_unavailable")
    objects = camera.get("objects") or []
    matches = [obj for obj in objects if obj.get("target_ref") == target_ref]
    if len(matches) != 1:
        raise ObservationUnavailable("target_unavailable")
    return matches[0]
