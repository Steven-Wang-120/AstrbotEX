"""Prepare the exact, frozen RGB images selected by the observation provider."""
import base64
import hashlib
import io

from .models import StepProblem

_DEFAULTS = {"max_images": 2, "max_edge": 640, "max_pixels": 12_000_000,
             "max_input_bytes": 2 * 1024 * 1024, "max_image_bytes": 256 * 1024,
             "max_request_bytes": 2 * 1024 * 1024}
_MAXIMUM = {"max_images": 2, "max_edge": 2048, "max_pixels": 24_000_000,
            "max_input_bytes": 8 * 1024 * 1024, "max_image_bytes": 1024 * 1024,
            "max_request_bytes": 8 * 1024 * 1024}


def image_budget(profile):
    supplied = (profile or {}).get("vlm_budget", {})
    if not isinstance(supplied, dict) or set(supplied) - _DEFAULTS.keys():
        raise StepProblem("rejected", "invalid_vlm_budget")
    limits = {**_DEFAULTS, **supplied}
    for key, value in limits.items():
        if type(value) is not int or not (0 if key == "max_images" else 1) <= value <= _MAXIMUM[key]:
            raise StepProblem("rejected", "invalid_vlm_budget")
    return limits


def prepare_images(reading, provider, limits):
    metadata = reading.assets
    if not metadata:
        return [], []
    if set(metadata) - {"camera1", "camera2"} or len(metadata) > limits["max_images"]:
        raise StepProblem("rejected", "image_count_exceeded")
    if provider is None:
        raise StepProblem("wait_observation", "reading_assets_unavailable")
    try:
        from PIL import Image
    except ImportError:
        raise StepProblem("rejected", "image_codec_unavailable") from None
    try:
        stored = reading.images
    except (LookupError, ValueError, RuntimeError, OSError):
        raise StepProblem("wait_observation", "reading_assets_unavailable") from None
    if set(stored) != set(metadata):
        raise StepProblem("wait_observation", "reading_assets_incomplete")
    parts, evidence = [], []
    for camera in sorted(metadata):
        raw, entry = stored[camera], metadata[camera]
        if (not isinstance(raw, bytes) or len(raw) > limits["max_input_bytes"] or
                entry.get("mime_type") != "image/jpeg" or entry.get("size_bytes") != len(raw) or
                hashlib.sha256(raw).hexdigest() != entry.get("sha256")):
            raise StepProblem("rejected", "image_integrity")
        try:
            with Image.open(io.BytesIO(raw)) as image:
                if image.format != "JPEG" or image.width * image.height > limits["max_pixels"]:
                    raise StepProblem("rejected", "image_format_or_size")
                image.load()
                if (image.mode == "RGB" and max(image.size) <= limits["max_edge"]
                        and len(raw) <= limits["max_image_bytes"]):
                    data, size = raw, image.size
                else:
                    image.thumbnail((limits["max_edge"], limits["max_edge"]), Image.Resampling.LANCZOS)
                    rgb = image.convert("RGB")
                    output = io.BytesIO()
                    rgb.save(output, "JPEG", quality=83)
                    data, size = output.getvalue(), rgb.size
        except (OSError, Image.DecompressionBombError):
            raise StepProblem("rejected", "invalid_image_content") from None
        if len(data) > limits["max_image_bytes"]:
            raise StepProblem("rejected", "model_image_too_large")
        digest = hashlib.sha256(data).hexdigest()
        evidence.append({"camera_id": camera, "source_sha256": entry["sha256"], "input_sha256": digest,
                         "width": size[0], "height": size[1]})
        parts.extend([{"type": "text", "text": camera + " RGB"},
                      {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," +
                       base64.b64encode(data).decode("ascii")}}])
    return parts, evidence
