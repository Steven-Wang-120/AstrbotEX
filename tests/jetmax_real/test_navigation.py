import math
from types import SimpleNamespace
import threading
import time
import pytest

from astrbot_ex.jetmax_language.navigation import mecanum_wheel_rates,relative_twist,stow_check
from astrbot_ex.jetmax_language.owners import Job,port_facts


def test_mecanum_rates_and_relative_geometry():
    profile={"wheel_radius_m":.1,"half_span_m":.2}
    assert mecanum_wheel_rates(0,1,0,profile)==(-10,10,10,-10)
    limits=dict(xy_tolerance_m=.01,yaw_tolerance_rad=.02,max_speed_mps=.3,max_yaw_rate=.1)
    params=dict(dx_m=.1,dy_m=0,dyaw_rad=.05,max_speed_mps=.5)
    start=(0,0,math.pi/2)
    assert relative_twist(start,start,params,limits)==pytest.approx((.1,0,.05))
    assert relative_twist(start,(0,.1,start[2]+.05),params,limits) is None


def test_unstowed_stale_or_loaded_arm_blocks_chassis():
    joints=("arm_base","arm_elbow","arm_shoulder")
    profile=dict(load="unloaded",stowed_raw_windows=dict.fromkeys(joints,[499,501]))
    joint=dict(phase="idle",position_raw={"state":"measured","value":500})
    sample=SimpleNamespace(snapshot={"joints":dict.fromkeys(joints,joint)})
    checked=[]
    observations=SimpleNamespace(check_source=lambda reading,port,max_age_ms:checked.append((port,max_age_ms)))
    stow_check(sample,profile,observations)
    assert set(checked)=={("joint_base",200),("joint_shoulder",200),("joint_elbow",200)}
    joint["position_raw"]["value"]=700
    with pytest.raises(ValueError,match="arm_not_stowed"):stow_check(sample,profile,observations)
    with pytest.raises(ValueError,match="payload"):stow_check(sample,dict(profile,load="unknown"),observations)


def test_exact_segment_cancel_prevents_later_segments():
    sent=[]
    canceled=[]
    admitted=threading.Event()
    class Client:
        def send_controlled_goal(self, request):
            sent.append((request.parent_authorization.session_id, request.segment_id))
            admitted.set()
            return SimpleNamespace(snapshot=lambda: {"state":"accepted"}, cancel=lambda: canceled.append("native-ref"))
    client=Client()
    auth=SimpleNamespace(session_id="parent", expires_monotonic_ns=time.monotonic_ns()+5_000_000_000)
    ctx=SimpleNamespace(actions=SimpleNamespace(request_parent_authorization=lambda cid, port:auth),
                        ros=SimpleNamespace(action_client=lambda port:client))
    job=Job(ctx,dict(command_id="cmd",lease_ms=5000,params={}),dict(catalog=SimpleNamespace(profile={}),observations=None))
    errors=[]
    def run():
        try:job.segment("move",object())
        except ValueError as exc:errors.append(str(exc))
    worker=threading.Thread(target=run)
    worker.start()
    assert admitted.wait(1)
    job.cancel()
    worker.join(1)
    with pytest.raises(ValueError,match="canceled"):job.segment("another",object())
    assert canceled==["native-ref"] and sent==[("parent","segment-1")] and errors==["canceled"]



def test_velocity_stops_then_requires_new_odom(monkeypatch):
    from astrbot_ex.jetmax_language import navigation
    limits=dict(max_speed_mps=.3,max_yaw_rate=.4,xy_tolerance_m=.01,yaw_tolerance_rad=.01,
                stopped_mps=.01,stopped_radps=.01,stop_window_ms=40)
    clock=[1_000_000_000]
    monkeypatch.setattr(navigation, "time", SimpleNamespace(monotonic_ns=lambda:clock[0],
                        sleep=lambda sec:clock.__setitem__(0,clock[0]+int(sec*1e9))))
    values=[]
    stops=[]
    odom=dict(position_m={"x":0.,"y":0.},orientation=dict(x=0.,y=0.,z=0.,w=1.),
              frame_id="odom",vx_mps=0.,vy_mps=0.,wz_radps=0.)
    def send(twist,stop=False):
        values.append((twist,stop,clock[0]))
        odom["vx_mps"]=twist[0]
    job=SimpleNamespace(profile={"chassis":limits,"mecanum_base":{"motion_tolerance":.01}},
        deadline=clock[0]+1_000_000_000,check=lambda:None,velocity=send,record_stop=stops.append)
    monkeypatch.setattr(navigation,"chassis_sample",lambda job:(odom,clock[0]))
    params=dict(duration_ms=80,vx_mps=.1,vy_mps=0.,wz_rps=0.,require_odom_feedback=True)
    result=navigation.execute_navigation(job,"mecanum_move_velocity",params)
    assert values[-1][:2]==((0.,0.,0.),True)
    assert stops[0]-values[-1][2]>=40_000_000 and result["stop_observed"]
