import asyncio
from dataclasses import replace
import hashlib
import io

import pytest
from PIL import Image

from astrbot_ex.core.step_input import TrustedControlContext
from astrbot_ex.jetmax_language.registry import Registry, DEFAULT_ROOT
from astrbot_ex.jetmax_language.viewpoints import policy_reference_valid, viewpoint_ids
from astrbot_ex.jetmax_language.search import SearchFrame, run_search
from astrbot_ex.jetmax_language.search_archive import SearchArchive

ACTION = "jetmax_basic_actions.search.v1"
PROFILE = {"sensor_origin":"real","vision_annotations_ready":True, "viewpoint_sequences":{"bench":["left","right"]},
           "search":{"viewpoint_sequence":"bench"}, "action_limits":{ACTION:{"max_duration_ms":[1,1000]}}}
PARAMS = {"target_query":"cup","scan_viewpoints_ref":"bench","max_duration_ms":900}
SCOPE = ("control-id","jetmax","bench-route","caller")
SEQUENCE = ("current","left","right")


def jpeg(index):
    buffer = io.BytesIO()
    Image.new("RGB",(8,6),(index*60,32,172)).save(buffer,format="JPEG")
    return buffer.getvalue()


class Owner:
    def __init__(self, matches=None, alter=None):
        self.calls = []
        self.matches = matches or {}
        self.alter = alter
        self.now = 0
        self.scope = ("ex-1", "step")

    async def settle(self, view, *, move):
        self.calls.append((view,move))
        self.now += 20
        return self.now

    async def capture(self, view, camera, query, stopped):
        assert camera == "camera1" and query == "cup"
        self.now += 4
        idx = SEQUENCE.index(view) + 1
        refs = tuple(dict(camera_id=camera,source_epoch="detect-1",stream_id="base",frame_id=idx,object_id=n)
                     for n in self.matches.get(view,[]))
        frame = SearchFrame(camera,"base",idx,"rgb-1","detect-1","real",
                            self.now,self.now,self.now,{"arm_base":{"value":idx*10,"unit":"raw"}},jpeg(idx),refs, *self.scope, joint_source_epoch="driver-1")
        return self.alter(frame) if self.alter and view == "left" else frame


async def scan(archive, owner, *, params=PARAMS, step="step", scope=SCOPE, execution="ex-1"):
    owner.scope = (execution, step)
    return await run_search(archive,scope,execution,step,catalog=Registry.load(manifests=(DEFAULT_ROOT/"manifests").glob("*.json")).freeze(PROFILE),
                            params=params,group="A",owner=owner,authorize_move=lambda:True,monotonic_ns=lambda:owner.now)


@pytest.mark.parametrize("candidates,outcome,n", [
    ({"current":["cup"]},"found",1),({"left":["cup"]},"found",2),({},"not_found",3),
    ({"left":["cup1","cup2"]},"ambiguous",2)])
def test_scan_results(tmp_path,candidates,outcome,n):
    archive = SearchArchive(tmp_path)
    owner = Owner(candidates)
    result = asyncio.run(scan(archive,owner))
    assert result["search_outcome"] == outcome
    assert result["completed_viewpoints"] == list(SEQUENCE[:n])
    assert owner.calls == [(v,v != "current") for v in SEQUENCE[:n]]
    assert (result["target_ref"] or {}).get("frame_id") == (n if outcome == "found" else None)
    second = Owner()
    assert asyncio.run(scan(SearchArchive(tmp_path),second)) == result
    assert second.calls == []
    for i, view in enumerate(result["views"],1):
        assert view["asset_sha256"] == hashlib.sha256(jpeg(i)).hexdigest()
        assert view["measured_joints"]["arm_base"]["unit"] == "raw"


@pytest.mark.parametrize("alter,reason", [
    (lambda f:None,"missing_frame"),(lambda f:replace(f, frame_id=1),"replayed_frame"),
    (lambda f:replace(f, source_epoch="new"),"visual_source_restarted"),
    (lambda f:replace(f, detection_epoch="new"),"visual_source_restarted"),
    (lambda f:replace(f, joint_source_epoch="driver-2"),"joint_source_restarted"),
    (lambda f:replace(f, detection_ns=0),"pre_settle_or_invalid_sample"),
    (lambda f:replace(f, measured_ns=0),"pre_settle_or_invalid_sample"),
    (lambda f:replace(f, received_ns=0),"pre_settle_or_invalid_sample"),
    (lambda f:replace(f, measured_ns=10**18),"pre_settle_or_invalid_sample"),
    (lambda f:replace(f, origin="sim_isaac"),"search_source_mismatch"),
    (lambda f:replace(f, execution_ref="other"),"reading_scope_mismatch"),
    (lambda f:replace(f, step_ref=None),"reading_scope_mismatch"),
    (lambda f:replace(f, jpeg=b"broken"),"invalid_rgb_jpeg"),
    (lambda f:replace(f, joints={"arm_base":{"unit":"raw","value":10}}),"repeated_measured_viewpoint"),
    (lambda f:replace(f, matches=None),"missing_detection")])
def test_partial_views_never_become_negatives(tmp_path,alter,reason):
    result = asyncio.run(scan(SearchArchive(tmp_path),Owner(alter=alter)))
    assert (result["search_outcome"],result["reason"],result["target_ref"]) == ("incomplete",reason,None)
    assert result["completed_viewpoints"] == ["current"]


def test_deadline_and_cancel_preserve_prefix(tmp_path):
    class Slow(Owner):
        async def settle(self,view,*,move):
            if move:
                entered.set()
                await asyncio.sleep(5)
            return await super().settle(view,move=move)
    async def check():
        nonlocal entered
        archive = SearchArchive(tmp_path)
        timed = await scan(archive,Slow(),params=dict(PARAMS,max_duration_ms=100))
        assert (timed["search_outcome"],timed["reason"]) == ("incomplete","timeout")
        entered = asyncio.Event()
        task = asyncio.create_task(scan(archive,Slow(),step="new-step"))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        result = archive.step(SCOPE,"ex-1","new-step")
        assert result["search_outcome"] == "incomplete" and result["reason"] == "cancelled"
        assert result["completed_viewpoints"] == ["current"]
    entered = asyncio.Event()
    asyncio.run(check())


def test_pinned_images_scope_and_archive_budget(tmp_path):
    archive = SearchArchive(tmp_path, max_bytes=len(jpeg(1)))
    result = asyncio.run(scan(archive,Owner()))
    assert result["reason"] == "search_archive_full"
    v = result["views"][0]
    lookup = dict(step_ref="step",viewpoint_id=v["viewpoint_id"],asset_sha256=v["asset_sha256"],offset=0,max_bytes=40)
    assert archive.chunk(SCOPE,"ex-1",lookup)["asset_chunk"]["total_bytes"] == len(jpeg(1))
    with pytest.raises(ValueError,match="execution_unavailable"):
        archive.chunk((*SCOPE[:-1],"another"),"ex-1",lookup)
    archive.release_images(SCOPE,"ex-1","step")
    with pytest.raises(ValueError,match="asset_unavailable"):
        archive.chunk(SCOPE,"ex-1",lookup)
    assert archive.step(SCOPE,"ex-1","step") == result


def test_real_scan_requires_b07_motion_authority(tmp_path):
    class RealOwner(Owner):
        async def capture(self, *args):
            return replace(await super().capture(*args), origin="real")
    owner = RealOwner()
    result = asyncio.run(run_search(SearchArchive(tmp_path), SCOPE, "ex-1", "step",
        catalog=Registry.load().freeze(dict(PROFILE, sensor_origin="real")),
        params=PARAMS, group="C", owner=owner, monotonic_ns=lambda:owner.now))
    assert (result["search_outcome"], result["reason"]) == ("incomplete", "real_motion_not_authorized")
    assert owner.calls == [("current", False)]


def test_producer_reboot_only_interrupts_open_scans(tmp_path):
    store = SearchArchive(tmp_path)
    finished = asyncio.run(scan(store, Owner()))
    config = dict(group="A", params=PARAMS, sequence=SEQUENCE)
    store.begin(SCOPE, "ex-2", "new-step", config)
    store.boot = "another-boot"
    assert store.step(SCOPE, "ex-2", "new-step")["reason"] == "producer_restarted"
    assert store.step(SCOPE, "ex-1", "step") == finished


def test_group_a_sequence_is_typed_and_bound():
    assert policy_reference_valid(PROFILE,"search.viewpoint_sequence",PARAMS)
    assert not policy_reference_valid(PROFILE,"search.viewpoint_sequence",dict(PARAMS,scan_viewpoints_ref="other"))
    for broken in (11,[],["left","left"],["current"],{"left":{}}):
        with pytest.raises(ValueError):
            viewpoint_ids({"viewpoint_sequences":{"bench":broken}},"bench")
    assert not policy_reference_valid(dict(PROFILE, search={"viewpoint_sequence":0.5}),"search.viewpoint_sequence")
