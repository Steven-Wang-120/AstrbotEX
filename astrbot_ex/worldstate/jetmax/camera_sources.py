"""Independent visual sources and their exact frame association."""

CAMERAS = {
    'camera1': ('camera', 'yolo_json', 'yolo_jpg'),
    'camera2': ('camera2', 'yolo2_json', 'yolo2_jpg'),
}
DETECTIONS = {ports[1]: camera for camera, ports in CAMERAS.items()}
RAW = {ports[0] for ports in CAMERAS.values()}
ANNOTATED = {ports[2] for ports in CAMERAS.values()}


def camera_summary(camera, slots, sources, pairing_window_ms):
    raw_port, det_port, ann_port = CAMERAS[camera]
    detection = slots[det_port]
    data = detection.data if sources[det_port]['status'] == 'ok' else None

    def describe(port):
        slot = slots[port]
        available = sources[port]['status'] == 'ok' and bool(slot.jpeg)
        image = slot.data or {}
        paired = bool(available and data and data['status'] == 'ok' and
                      image.get('stream_id') and image.get('stream_id') == data['stream_id'] and
                      image.get('frame_id') == data['frame_id'] and
                      (not detection.retired or slot.received_ns >= detection.epoch_started_ns) and
                      (not slot.retired or detection.received_ns >= slot.epoch_started_ns) and
                      abs(slot.received_ns - detection.received_ns) <= pairing_window_ms * 1e6)
        return dict(available=available, pairing='paired' if paired else 'unpaired',
                    sha256=slot.jpeg_hash if available else None,
                    source_epoch=slot.epoch or None, frame_id=image.get('frame_id'),
                    stream_id=image.get('stream_id'), source_stamp_ns=image.get('source_stamp_ns'),
                    reason=None if available else sources[port]['error'] or sources[port]['status'])

    objects = []
    if data:
        for obj in data['objects']:
            target = dict(camera_id=camera, source_epoch=detection.epoch,
                          stream_id=data['stream_id'], frame_id=data['frame_id'],
                          object_id=obj['object_id'])
            objects.append({**obj, 'target_ref': target})
    return dict(camera_id=camera, source_epoch=detection.epoch or None,
                detection_port=det_port, raw_port=raw_port, annotation_port=ann_port,
                detections_complete=bool(data and data['status'] == 'ok' and not data['truncated']),
                stream_id=data['stream_id'] if data else None,
                frame_id=data['frame_id'] if data else None, objects=objects,
                raw=describe(raw_port), annotated=describe(ann_port))
