import sys, time, math, statistics, json, os
from arm_step_guard import ArmStepGuard
import rclpy
from rclpy.action import ActionClient
from jetmax_joint_interfaces.msg import JointState
from jetmax_joint_interfaces.action import MoveServoRaw
from jetmax_joint_interfaces.srv import StopJoint

joint, target, duration = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
minimum, maximum, expected = map(int, sys.argv[4:7])
if not minimum <= target <= maximum or not 2000 <= duration <= 13000:
    raise SystemExit('Probe target or duration is outside its single-step bounds')
arm = ('arm_base', 'arm_shoulder', 'arm_elbow')
stock = {'arm_base': (0,1000,210), 'arm_shoulder': (0,700,80), 'arm_elbow': (470,1000,80)}
if joint not in arm:
    raise SystemExit('Probe requires one arm axis')
stock_lo,stock_hi,step_max=stock[joint]
distance=abs(target-expected)
if not stock_lo <= minimum <= maximum <= stock_hi or not 8 <= distance <= step_max or distance/duration > .030:
    raise SystemExit('Outside stock interval or supervised single-segment bounds')
rclpy.init()
n = rclpy.create_node('supervised_single_step')
latest = {}
trace = []
began = time.monotonic()
return_guard = None
last_session = {}
def receive(j, m):
    now = time.monotonic()
    read_ns = m.received_at.sec * 10**9 + m.received_at.nanosec
    valid = (m.feedback_valid and m.backend == 'real' and not m.error
             and 0 <= time.time_ns() - read_ns < 250_000_000)
    if valid:
        last_session[j] = getattr(m, "session_id", None)
    if valid and j == joint and return_guard is not None:
        return_guard.observe(now, m)
    value = int(m.position_raw) if valid else None
    latest[j] = (now, value)
    trace.append((round(now - began, 4), j, value))
subscriptions = [n.create_subscription(JointState, f'/jetmax_hw/{j}/state', lambda m, j=j: receive(j, m), 10) for j in arm]
action = ActionClient(n, MoveServoRaw, f'/jetmax_hw/{joint}/move')
stop = n.create_client(StopJoint, f'/jetmax_hw/{joint}/stop')
origin = {}
move_since=None
progress=None
progress_at=None
out = dict(joint=joint, commanded_raw=target, duration_ms=duration, commanded=False, status='BLOCKED')
def sample():
    rclpy.spin_once(n, timeout_sec=.035)
def guard():
    global progress,progress_at
    now=time.monotonic()
    for j in arm:
        t, p=latest.get(j,(0,None))
        if p is None or now-t > .27:
            raise RuntimeError(f'Feedback is missing or stale on {j}')
        if j != joint and abs(p-origin[j]) > 5:
            raise RuntimeError(f'Unexpected movement of {j}: {origin[j]} -> {p}')
        if j == joint and not min(origin[j],target)-8 <= p <= max(origin[j],target)+8:
            raise RuntimeError(f'Unexpected position on {j}: {p}')
        if j == joint and return_guard is not None:
            return_guard.check(now, p)
        elif j == joint and move_since is not None:
            delta=(p-origin[j]) * (1 if target>origin[j] else -1)
            if progress is None or delta>=progress+3:
                progress=delta
                progress_at=now
            if now-move_since>1.5 and abs(p-target)>14 and now-progress_at>1.3:
                raise RuntimeError(f'Motion stopped progressing on {j} at raw={p}; check clearance and load')
def await_f(f, seconds):
    end=time.monotonic()+seconds
    while not f.done() and time.monotonic()<end:
        sample()
        guard()
    if not f.done():
        raise RuntimeError('ROS request timed out')
    return f.result()
try:
    end=time.monotonic()+4.0
    while time.monotonic()<end and not (len(latest)==3 and action.server_is_ready() and stop.service_is_ready()):
        sample()
    stable_until=time.monotonic()+1.6
    earliest=time.monotonic()-began
    while time.monotonic()<stable_until:
        sample()
    for j in arm:
        p=[v for t,k,v in trace if k==j and t>=earliest and v is not None]
        if len(p)<12 or max(p)-min(p)>6 or abs(statistics.median(p[:len(p)//2])-statistics.median(p[len(p)//2:]))>2:
            raise RuntimeError(f'Position not stable or insufficient readback on {j}: {len(p)} samples, {min(p) if p else None} to {max(p) if p else None}')
        origin[j]=round(statistics.median(p))
    if abs(origin[joint]-expected)>3 or not minimum<=origin[joint]<=maximum:
        raise RuntimeError(f'Unexpected initial position: {origin}')
    fixed=json.loads(os.environ.get('JETMAX_RANGE_FIXED','{}'))
    if any(j not in arm or j==joint or abs(origin[j]-expected_raw)>7 for j,expected_raw in fixed.items()):
        raise RuntimeError(f'Stationary axes outside approved reference pose: {origin}')
    guard()
    out['origin']=origin
    g=MoveServoRaw.Goal()
    g.target_raw=target
    g.duration_ms=duration
    out['commanded']=True
    move_since=time.monotonic()
    import uuid
    from pathlib import Path
    from unique_identifier_msgs.msg import UUID
    ident=uuid.uuid4()
    out['goal_id']=ident.hex
    with Path(sys.argv[7]+'.submit').open('x') as f:
        json.dump(dict(goal_id=ident.hex,joint=joint,target_raw=target,start=origin),f);f.flush();os.fsync(f.fileno())
    if joint in ('arm_elbow', 'arm_shoulder'):
        return_guard = ArmStepGuard(ident.hex, origin[joint], target, duration, time.monotonic(), last_session.get(joint))
    h=await_f(action.send_goal_async(g,goal_uuid=UUID(uuid=list(ident.bytes))),1.3)
    if not h.accepted:
        out['commanded']=False
        raise RuntimeError('Motion command rejected')
    result=await_f(h.get_result_async(),duration/1000+2.6)
    if return_guard is not None and return_guard.written is None:
        raise RuntimeError('Result without matching board write confirmation')
    out['ros_status']=result.status
    out['outcome']=result.result.outcome
    end=time.monotonic()+.8
    while time.monotonic()<end:
        sample()
        guard()
    out['final']={j:latest[j][1] for j in arm}
    if result.status!=4 or result.result.outcome!='target_observed' or abs(out['final'][joint]-target)>7 or abs(out['final'][joint]-origin[joint])<5:
        raise RuntimeError('Requested movement was not confirmed by position readback')
    out['status']='READBACK_PASS'
except Exception as exc:
    out['error']=str(exc)
    if out['commanded'] and stop.service_is_ready():
        f=stop.call_async(StopJoint.Request())
        end=time.monotonic()+1.0
        while not f.done() and time.monotonic()<end:
            sample()
        out['stop_response_seen']=f.done()
finally:
    if return_guard is not None:
        out['arm_progress_monitor'] = dict(
            startup_limit_s=return_guard.startup_limit,
            write_observed=return_guard.written is not None,
            progress_raw=return_guard.progress,
            last_progress_after_write_s=(None if return_guard.progress_at is None else
                                         return_guard.progress_at - return_guard.written))
    out['samples']=trace
    with open(sys.argv[7], 'w') as fh:
        json.dump(out,fh,indent=2)
    print(json.dumps({k:v for k,v in out.items() if k!='samples'}),flush=True)
    n.destroy_node()
    rclpy.shutdown()
sys.exit(out['status'] != 'READBACK_PASS')
