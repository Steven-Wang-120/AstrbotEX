import base64
import hashlib
import time

import cv2
import numpy as np
import pytest

from astrbot_ex.fixed_wrist.bridge import accept, boot_id
from astrbot_ex.fixed_wrist.measure import locate, surface
from scripts.fixed_wrist.calibrate import mechanical, rigid
from tests.jetmax_real.test_fixed_wrist import fixture_profile


def test_calibrated_depth_recovers_known_block_center():
    mask = np.zeros((100, 100), np.uint8)
    mask[34:67, 34:67] = 1
    intr = dict(
        width=100,
        height=100,
        fx=300.0,
        fy=300.0,
        cx=50.0,
        cy=50.0,
        coeff=[0.0] * 5,
        model="NONE",
    )
    seg = dict(
        height=100,
        width=100,
        objects=[
            dict(
                class_name="cube",
                target_ref="block",
                mask_png=base64.b64encode(cv2.imencode(".png", mask)[1]).decode(),
            )
        ],
    )
    z = np.where(mask, 0.300, np.nan)
    t = np.diag([1.0, -1.0, -1.0, 1.0])
    t[:3, 3] = [0.15, 0, 0.33]
    profile = dict(
        table_plane=[0, 0, 1, 0], block_size_m=[0.03] * 3, surface_error_m=0.001
    )
    np.testing.assert_allclose(
        locate(seg, z, intr, t, profile)["center_m"], [0.15, 0, 0.015], atol=0.00001
    )
    np.testing.assert_allclose(surface(seg, z, intr, t), [0.15, 0, 0.03], atol=0.00001)
    with pytest.raises(ValueError, match="depth_support"):
        locate(seg, z * np.nan, intr, t, profile)
    with pytest.raises(ValueError, match="ambiguous"):
        locate(dict(seg, objects=seg["objects"] * 2), z, intr, t, profile)


def test_fits_and_independent_holdout():
    xyz = np.array([[1, 0, 1], [0, 2, 3], [4, 1, 6], [2, 2, 1.0]])
    t = rigid(xyz, xyz + [2, 1, 4])
    np.testing.assert_allclose(t[:3, 3], [2, 1, 4])
    pts = [[0, 0, 12], [0, 20, 12], [30, 0, 12], [12, 12, 13]]
    ledger = dict(
        block_size_mm=[30] * 3,
        table_points_base_mm=[
            dict(pose_id=str(i), split="fit" if i < 3 else "holdout", xyz_mm=v)
            for i, v in enumerate(pts)
        ],
    )
    result = mechanical(ledger)
    assert result["table_holdout_mm"] == pytest.approx([1.0])
    ledger["table_points_base_mm"][-1]["pose_id"] = "0"
    with pytest.raises(ValueError, match="independent_holdout"):
        mechanical(ledger)


def test_nano_frame_must_match_original_bytes_epoch_and_boot(tmp_path):
    jpeg = b"test-original"
    ident = dict(
        camera_id="camera1", frame_id="23", source_epoch="epoch", stream_id="gemini"
    )
    frame = dict(
        origin="nano",
        boot=boot_id(),
        identity=ident,
        sha256=hashlib.sha256(jpeg).hexdigest(),
        jpeg=base64.b64encode(jpeg).decode(),
        captured_ns=time.monotonic_ns(),
    )
    reply = dict(identity=ident, sha256=frame["sha256"])
    accept(tmp_path, frame, reply)
    original = (tmp_path / "camera1.json").read_bytes()
    for broken in [
        dict(frame, boot="retired"),
        dict(frame, origin="replay"),
        dict(frame, jpeg="YWJj"),
        dict(frame, identity=dict(ident, source_epoch="changed")),
    ]:
        with pytest.raises(ValueError, match="capture_mismatch"):
            accept(tmp_path, broken, reply)
    assert (tmp_path / "camera1.json").read_bytes() == original


def test_bad_holdout_or_direction_blocks_command():
    from astrbot_ex.fixed_wrist.planner import Planner

    p = fixture_profile()["fixed_wrist"]
    for key, value in (
        ("holdout_error_m", p["clearance_margin_m"]),
        ("capture_timing_verified", False),
        ("driver_limits", dict(p["driver_limits"], gripper=[45, 75])),
        ("pad_axis_tcp", [0.0, 0.0, 0.0]),
    ):
        with pytest.raises(ValueError):
            Planner(dict(p, **{key: value}))


def test_link_hits_fixture_while_tcp_is_clear():
    from astrbot_ex.fixed_wrist.planner import Planner

    p = fixture_profile()["fixed_wrist"]
    p["keepout_boxes_m"] = [[[0.006, 0.010], [-0.004, 0.004], [0.14, 0.16]]]
    with pytest.raises(ValueError, match="link_clearance"):
        Planner(p).checked(p["raw_at_zero"])
