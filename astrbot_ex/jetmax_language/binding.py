"""Bind EX's decision observation and the camera-local target to the same exposure."""

import time

SOURCE = "fixed_wrist_targets"


def decorate(reading, registry, *, publish=False, max_age_ms=200):
    base = reading.snapshot.get("fixed_wrist", {}).get("camera1")
    if not base or not base.get("validated_exposure") or not base.get("driver"):
        return
    ident = base["identity"]
    stamp = base["captured_ns"]
    age = time.monotonic_ns() - stamp
    if not 0 <= age <= max_age_ms * 1_000_000:
        return
    camera = reading.snapshot["cameras"]["camera1"]
    objects = camera["objects"]
    if any(
        any(obj["target_ref"].get(k) != v for k, v in ident.items()) for obj in objects
    ):
        return
    epoch = ident["source_epoch"]
    payload = dict(
        stream_id=ident["stream_id"],
        frame_id=ident["frame_id"],
        camera_id="camera1",
        objects=[
            dict(object_id=obj["target_ref"]["object_id"], track_session=epoch)
            for obj in objects
        ],
    )

    def matching(item):
        return (
            item["source_epoch"] == epoch
            and item["data"] == payload
            and item["health"]["status"] == "ok"
        )

    current = registry.snapshot([SOURCE])
    if publish and not any(matching(item) for item in current):
        registry.ingest(
            SOURCE,
            payload,
            source_epoch=epoch,
            seq=stamp,
            source_timestamp=time.time() - age / 1e9,
        )
        current = registry.snapshot([SOURCE])
    for item in current:
        if matching(item):
            for obj in objects:
                obj["target_ref"] = dict(
                    obj["target_ref"],
                    observation_id=item["observation_id"],
                    track_session=epoch,
                )
                for row in base.get("objects", ()):
                    ref = row.get("target_ref", {})
                    if (all(ref.get(k) == v for k, v in ident.items())
                            and ref.get("object_id") == obj["target_ref"]["object_id"]):
                        row["target_ref"] = obj["target_ref"]
                if obj["target_ref"]["object_id"] == (base.get("target_ref") or {}).get(
                    "object_id"
                ):
                    base["target_ref"] = obj["target_ref"]
