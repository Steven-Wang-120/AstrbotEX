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


def test_gemini_bias_noise_and_flying_edges():
    rng = np.random.default_rng(52)
    mask = np.zeros((120, 160), np.uint8)
    mask[45:76,65:96] = 1
    intr = dict(width=160,height=120,fx=300.,fy=300.,cx=80.,cy=60.,coeff=[0.]*5,model="NONE")
    obj = dict(class_name="cube",target_ref="cube",mask_png=base64.b64encode(cv2.imencode(".png",mask)[1]).decode())
    seg = dict(height=120,width=160,objects=[obj])
    depth = np.where(mask, 0.303+rng.normal(0,0.001,mask.shape), np.nan)
    edge = mask - cv2.erode(mask,np.ones((5,5),np.uint8))
    depth[edge.astype(bool)] = 0.228
    depth[53:72:4,73:94:4] = 0.228
    transform = np.diag([1.,-1.,-1.,1.])
    transform[:3,3] = [.15,0,.33]
    p = dict(depth_bias_m=.003,mask_erode_px=2,block_size_m=[.03]*3,
             table_plane=[0.,0.,1.,0.],surface_error_m=.003)
    result=locate(seg,depth,intr,transform,p)
    assert np.linalg.norm(np.array(result["center_m"])-[.15,0,.015]) <= .003
    assert np.linalg.norm(surface(seg,depth,intr,transform,p)-[.15,0,.03]) <= .003


@pytest.mark.parametrize("budget,accepted", [(1000,True),(200,False)])
def test_gemini_frame_age_through_merge_and_pin(tmp_path,budget,accepted):
    from types import SimpleNamespace
    from astrbot_ex.fixed_wrist.bridge import ReadingSource
    from astrbot_ex.fixed_wrist.segment import SegmentObservations
    p = dict(vision_mode="gemini_only",max_frame_age_ms=budget)
    now=time.monotonic_ns()
    ident=dict(camera_id="camera1",frame_id="1",source_epoch="a",stream_id="rgb")
    jpeg=b"rgb"; sha=hashlib.sha256(jpeg).hexdigest()
    frame=dict(identity=ident,origin="nano",boot=boot_id(),sha256=sha,jpeg=base64.b64encode(jpeg).decode(),
               raw=[500]*3,driver="session",captured_ns=now-576_000_000,validated_exposure=True)
    reply=dict(identity=ident,sha256=sha,objects=[],profile_hash="test",models={},surface_m=[0,0,.1])
    accept(tmp_path,frame,reply)
    world=dict(images={},received_monotonic_ns={},snapshot=dict(cameras={},sources={}))
    merged=ReadingSource(tmp_path,p).merge(world)["snapshot"]
    assert merged["sources"]["camera2"]["status"]=="disabled_by_profile"
    assert ("camera1" in merged["fixed_wrist"]) == accepted
    if accepted:
        read=SimpleNamespace(snapshot=merged,session="s",generation=1)
        records=[]
        pin=SegmentObservations(SimpleNamespace(read=lambda **kw:read),read,
                                lambda port,stamp:records.append((port,stamp)),p)
        pin.read();pin.pin("arm_base_move",[merged["fixed_wrist"]["camera1"]])
        assert records == [("arm_base_move",frame["captured_ns"])]


def test_empty_route_marker_identity_and_displacement():
    from astrbot_ex.fixed_wrist.empty_route import screw_motion_error
    ref = np.array([[0., .050, .011], [.005, -.059, .012], [.001, -.002, .031]])
    assert screw_motion_error(ref,ref[::-1],np.array([0.,0.,.007])) == pytest.approx(.007)
    assert screw_motion_error(ref,ref,np.array([0.,0.,.009])) == pytest.approx(.009)
    with pytest.raises(ValueError,match="identity_changed"):
        screw_motion_error(ref,np.vstack((ref,ref[0]+.001)),np.zeros(3))


def test_empty_route_from_preflight_readback():
    from astrbot_ex.fixed_wrist.empty_route import WAYPOINTS
    from astrbot_ex.fixed_wrist.kinematics import JOINT_NAMES
    from astrbot_ex.fixed_wrist.planner import Planner
    import json
    from pathlib import Path

    f = json.loads((Path(__file__).resolve().parents[2]/'deploy/fixed_wrist/real.json').read_text())['fixed_wrist']
    assert f['mode']=='observe' and f['driver_limits']['gripper']==[10,83]
    planner=Planner(dict(f,capture_timing_verified=True))
    raw=np.array([504,324,536])
    for xyz in WAYPOINTS:
        segments=planner.route(raw,xyz)
        assert segments
        for port,goal in segments:
            raw[JOINT_NAMES.index(port.removesuffix('_move'))]=goal['target_raw']
        assert np.linalg.norm(planner.checked(raw)-xyz)<.008


def test_segment_check_agrees_with_individual_ticks():
    from pathlib import Path
    import json
    import math
    from astrbot_ex.fixed_wrist.planner import Planner

    profile = json.loads((Path(__file__).resolve().parents[2] /
                          'deploy/fixed_wrist/real.json').read_text())['fixed_wrist']
    planner = Planner(dict(profile, capture_timing_verified=True))
    rng = np.random.default_rng(817)
    results = set()
    for axis in range(3):
        for _ in range(40):
            start = rng.uniform(planner.box[:, 0], planner.box[:, 1])
            target = rng.uniform(*planner.box[axis])
            ticks = np.linspace(start[axis], target, max(2, math.ceil(abs(target-start[axis]))+1))
            expected = True
            try:
                for tick in ticks:
                    pose = start.copy()
                    pose[axis] = tick
                    planner.checked(pose)
            except ValueError:
                expected = False
            results.add(expected)
            if expected:
                planner.check_segment(start, axis, target)
            else:
                with pytest.raises(ValueError):
                    planner.check_segment(start, axis, target)
    assert results == {True, False}


def test_compact_marker_pixels_equal_native_support():
    from astrbot_ex.fixed_wrist.empty_route import compact_exposure, marker_windows, native_planes, unpack_planes

    rgb = np.full((88, 124, 3), (70, 175, 65), np.uint8)
    for xy in [(23, 24), (93, 24), (83, 65)]:
        cv2.circle(rgb, xy, 5, (15, 15, 15), -1)
    depth = np.arange(88*124, dtype=np.uint16).reshape(88,124)
    jpeg = cv2.imencode('.jpg', rgb)[1].tobytes()
    frame = dict(intrinsics={'height':88,'width':124}, sha256=hashlib.sha256(jpeg).hexdigest(),
                 jpeg=base64.b64encode(jpeg).decode(),
                 depth_png_mm=base64.b64encode(cv2.imencode('.png',depth)[1]).decode())
    dark,green,z = native_planes(frame)
    compact = compact_exposure(frame)
    wire_dark,wire_green,wire_z = unpack_planes(compact)
    assert np.array_equal(dark,wire_dark)
    windows = list(marker_windows(dark))
    assert len(windows)==3
    for _,_,_,u,v,h in windows:
        region = np.s_[v-h:v+h+1,u-h:u+h+1]
        active = green[region]
        assert np.array_equal(active,wire_green[region])
        assert np.array_equal(z[region][active],wire_z[region][active])
    import zlib
    compact['marker_coverage'] = base64.b64encode(zlib.compress(np.packbits(np.zeros_like(dark)).tobytes())).decode()
    with pytest.raises(ValueError, match='missing_marker_pixels'):
        unpack_planes(compact)
