"""Bounded three-pose commissioning over a dedicated SSH stream and native ROS actions."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import select
import shlex
import subprocess
import sys
import threading
import time
import uuid

import numpy as np

from astrbot_ex.fixed_wrist import digest
from astrbot_ex.fixed_wrist.empty_route import EmptyView, WAYPOINTS, screw_motion_error, compact_exposure
from astrbot_ex.fixed_wrist.kinematics import JOINT_NAMES
from astrbot_ex.fixed_wrist.planner import Planner


def packet(stream, row):
    stream.write(json.dumps(row, allow_nan=False).encode()+b'\n')
    stream.flush()


def receive(stream, seconds):
    if not select.select([stream],[],[],seconds)[0]:
        raise TimeoutError('empty_route_peer_timeout')
    data = stream.readline(4_000_001)
    if not data.endswith(b'\n') or len(data)>4_000_000:
        raise ValueError('incomplete_empty_route_packet')
    return json.loads(data)


def station(args, planner):
    command = shlex.join([args.remote_root+'/start-capture','--empty-route',str(args.start_index)])
    reference = None
    baseline_base_raw = None
    reference_frame = None
    if args.reference:
        saved = json.loads(args.reference.read_bytes())
        reference_frame = saved['frame']
        if (saved['phase'] != 'baseline' or saved['profile_hash'] != digest(planner.p)
                or reference_frame['exposure_pwm_deg'] != planner.p['release_deg']):
            raise ValueError('invalid_saved_baseline')
        original = EmptyView(reference_frame, planner)
        reference, baseline_base_raw = original.screws(), float(original.raw[0])
    proc = subprocess.Popen(['ssh','-T','-o','BatchMode=yes','--',args.ssh,command],
                            stdin=subprocess.PIPE,stdout=subprocess.PIPE)
    visual = [[] for _ in WAYPOINTS]
    number = 0
    try:
        while True:
            msg = receive(proc.stdout,30)
            if 'result' in msg:
                msg['start_index'] = args.start_index
                msg['visual_checks'] = visual
                msg['visually_verified'] = [len(rows) == 3 and all(r == 'passed' for r in rows) for rows in visual]
                packet_path = args.output/'result.json'
                packet_path.write_text(json.dumps(msg,indent=2)+'\n')
                if msg['result']!='passed':
                    raise RuntimeError(str(msg))
                break
            frame = msg['frame']
            if msg['profile_hash'] != digest(planner.p):
                raise ValueError('station_profile_changed')
            view = EmptyView(frame,planner)
            phase, index = msg['phase'], msg['waypoint']
            if index not in (0,1,2) or phase not in ('opening','baseline','travel','arrival'):
                raise ValueError('unknown_empty_route_stage')
            number += 1
            path = args.output/f'{number:04d}-{phase}-{index}.json'
            path.write_text(json.dumps(msg)+'\n')
            goal = WAYPOINTS[index]
            route = planner.route(view.raw,goal,include_stationary=True)
            reply = dict(identity=frame['identity'],profile_hash=msg['profile_hash'],route=route)
            try:
                if reference_frame is not None and (
                        frame['driver'] != reference_frame['driver']
                        or frame['boot'] != reference_frame['boot']
                        or frame['exposure_pwm_deg'] != reference_frame['exposure_pwm_deg']):
                    raise ValueError('baseline_session_changed')
                if phase in ('baseline','arrival'):
                    expected_base = (baseline_base_raw if phase == 'baseline' else
                                     np.rint(planner.zero[0]+planner.scale[0]*np.arctan2(goal[1],goal[0])))
                    if expected_base is not None and abs(view.raw[0]-expected_base) > 5:
                        raise ValueError('base_heading_changed')
                    screws = view.screws()
                    if reference is None:
                        if phase!='baseline':
                            raise ValueError('missing_10deg_reference')
                        reference,baseline_base_raw = screws,float(view.raw[0])
                    offset_error = (view.tcp-np.array(goal))@view.turn[:3,:3] if phase=='arrival' else np.zeros(3)
                    reply['marker_error_m'] = screw_motion_error(reference,screws,offset_error)
                    reply['visual_status'] = ('passed' if reply['marker_error_m'] <= .008 else 'displacement_over_8mm')
                    reply['markers_local_m'] = screws.tolist()
                reply['accepted'] = True
            except ValueError as exc:
                reason = str(exc)
                if reason in ('empty_route_screws_not_visible', 'empty_route_screw_identity_changed', 'missing_10deg_reference'):
                    reply.update(accepted=True, visual_status=reason)
                else:
                    reply.update(accepted=False,reason=reason)
            if phase == 'arrival' and reply.get('accepted'):
                visual[index].append(reply['visual_status'])
            path.with_suffix('.check.json').write_text(json.dumps(reply,indent=2)+'\n')
            packet(proc.stdin,reply)
    finally:
        proc.stdin.close()
        proc.stdout.close()
        if proc.wait(timeout=15):
            raise RuntimeError('Nano empty-route session failed; see its result and journal')


def nano(args, planner):
    import rclpy
    import yaml
    from rclpy.action import ActionClient
    from jetmax_joint_interfaces.action import MoveServoRaw, SetGripperAngle
    from jetmax_joint_interfaces.srv import StopJoint
    from unique_identifier_msgs.msg import UUID
    from scripts.fixed_wrist.nano_bridge import NanoCapture, stamp

    p = planner.p
    if hashlib.sha256(args.driver_config.read_bytes()).hexdigest()!=p['driver_config_sha256']:
        raise ValueError('active_driver_config_mismatch')
    cfg = yaml.safe_load(args.driver_config.read_bytes())['joints']
    tolerance = {name: cfg[name]['tolerance_raw'] for name in JOINT_NAMES}
    rclpy.init()
    node = rclpy.create_node('fixed_wrist_empty_route')
    capture = NanoCapture(node,p,args.driver_config)
    state = capture.latest_joint_state
    thread = threading.Thread(target=rclpy.spin,args=(node,),daemon=True)
    thread.start()
    journal = (args.output/'segments.jsonl').open('x',buffering=1)
    seen = {}
    driver = epoch = None
    floor = 0
    waypoints_done = 0

    def event(*, durable=True, **row):
        print(json.dumps(row,allow_nan=False),file=journal,flush=True)
        if durable:
            os.fsync(journal.fileno())

    def joints(active=None):
        raw = []
        for name in (*JOINT_NAMES,'gripper'):
            m = state.get(name)
            if (m is None or m.backend!='real' or (m.error and name!=active) or m.session_id!=driver
                    or not m.control_enabled or not m.motion_configured
                    or not 0<=time.time_ns()-stamp(m.published_at)<=250_000_000
                    or (name!=active and m.phase!='idle')):
                event(durable=False,driver_not_ready=name,phase=getattr(m,'phase',None),
                      error=getattr(m,'error',None),goal_id=getattr(m,'goal_id',None),
                      position_raw=getattr(m,'position_raw',None),
                      data_age_ms=(time.time_ns()-stamp(m.published_at))/1e6 if m else None)
                raise ValueError('empty_route_driver_not_ready:'+name)
            if name!='gripper':
                if (m.tolerance_raw!=tolerance[name] or not m.feedback_valid
                        or not 0<=time.time_ns()-stamp(m.received_at)<=250_000_000):
                    raise ValueError('empty_route_feedback_lost:'+name)
                raw.append(m.position_raw)
        return np.array(raw)

    def sample(phase,index):
        nonlocal driver,epoch
        requested_at = max(floor, time.monotonic_ns())
        end = time.monotonic()+6
        while time.monotonic()<end:
            frame = capture.next_frame(seen,deadline=end,paired_only=True,after_ns=requested_at)
            if frame['captured_ns']>requested_at and frame['validated_exposure']:
                break
        else:
            raise TimeoutError('empty_route_fresh_verified_exposure_missing')
        if driver is None:
            driver,epoch=frame['driver'],frame['identity']['source_epoch']
        if not driver or frame['driver']!=driver or frame['identity']['source_epoch']!=epoch:
            raise ValueError('empty_route_session_changed')
        if phase!='opening' and frame['exposure_pwm_deg']!=p['release_deg']:
            raise ValueError('empty_route_opening_unverified')
        native = json.dumps(frame,allow_nan=False,separators=(',',':')).encode()
        native_hash = hashlib.sha256(native).hexdigest()
        with (args.output/(native_hash+'.json')).open('xb') as archive:
            archive.write(native)
        compact = compact_exposure(frame)
        send_age_ms = (time.monotonic_ns()-frame['captured_ns']) / 1e6
        packet(sys.stdout.buffer,dict(frame=compact,phase=phase,waypoint=index,
                                      native_sha256=native_hash,profile_hash=digest(p)))
        route = planner.route(frame['raw'],WAYPOINTS[index],include_stationary=True)
        reply = receive(sys.stdin.buffer,5)
        if not reply.get('accepted'):
            raise ValueError(reply.get('reason','optical_check_failed'))
        reply_age_ms = (time.monotonic_ns()-frame['captured_ns']) / 1e6
        if (reply['identity']!=frame['identity'] or reply['profile_hash']!=digest(p)
                or not 0<=reply_age_ms<=p['max_frame_age_ms']):
            event(phase=phase,send_age_ms=send_age_ms,reply_age_ms=reply_age_ms)
            raise ValueError('empty_route_stale_or_unpaired_frame')
        raw = joints()
        if np.max(np.abs(raw-frame['raw']))>5:
            raise ValueError('empty_route_pose_changed')
        if reply['route']!=[list(s) for s in route]:
            raise ValueError('workstation_route_mismatch')
        event(durable=False,phase=phase,index=index,identity=frame['identity'],raw=raw.tolist(),
              exposure_raw=frame['raw'],send_age_ms=send_age_ms,reply_age_ms=reply_age_ms,marker_error_m=reply.get('marker_error_m'),
              visual_status=reply.get('visual_status'))
        return frame,route,raw

    confirmed_targets = {}

    def needs_command(name, target, raw):
        # A first command gets its own receipt even when the start pose is close.
        return (confirmed_targets.get(name) != target
                or abs(raw[JOINT_NAMES.index(name)] - target) > tolerance[name])

    def move(name,params,index):
        nonlocal floor
        pwm = name=='gripper'
        kind = SetGripperAngle if pwm else MoveServoRaw
        client, stop = clients[name]
        ident = uuid.uuid4()
        submitted = False
        result_future = None
        try:
            if not client.server_is_ready() or not stop.service_is_ready():
                raise ValueError('joint_endpoint_unavailable:'+name)
            # Persist the intended native Goal before acquiring its final exposure.
            # SD-card sync and endpoint discovery can each consume the frame-age budget.
            event(intent=ident.hex,joint=name,params=params,index=index)
            frame, route, raw = sample('opening' if pwm else 'travel',index)
            if not pwm:
                remaining = [(port, item) for port,item in route
                             if needs_command(port.removesuffix('_move'), item['target_raw'], raw)]
                if not remaining or remaining[0] != (name+'_move',params):
                    raise ValueError('prewrite_plan_changed')
            if not pwm:
                j = JOINT_NAMES.index(name)
                current = joints()
                planner.check_segment(current,j,params['target_raw'])
            goal = kind.Goal()
            for k,v in params.items():
                setattr(goal,k,float(v) if pwm else v)
            age_ms = (time.monotonic_ns()-frame['captured_ns']) / 1e6
            if not 0 <= age_ms <= p['max_frame_age_ms'] or np.max(abs(joints()-raw))>5:
                event(prewrite_age_ms=age_ms, expected_raw=raw.tolist())
                raise ValueError('prewrite_state_changed')
            until = time.monotonic()+params.get('duration_ms',0)/1000+3
            def wait(future):
                while not future.done():
                    if time.monotonic()>until:
                        raise TimeoutError('native_goal_deadline')
                    values = joints(active=name)
                    for i,j in enumerate(JOINT_NAMES):
                        if j!=name and abs(values[i]-raw[i])>5:
                            raise ValueError('uncommanded_axis_moved')
                    with capture.lock:
                        if (capture.epochs['camera1']!=epoch or time.time_ns()-capture.last['camera1']
                                > p['max_frame_age_ms']*1e6):
                            event(camera_age_ms=(time.time_ns()-capture.last['camera1'])/1e6,
                                  same_camera_epoch=capture.epochs['camera1']==epoch, joint=name, durable=False)
                            raise ValueError('camera_lost_during_segment')
                    time.sleep(.015)
                return future.result()
            event(durable=False,submit=ident.hex,joint=name,params=params)
            if (time.monotonic_ns()-frame['captured_ns'])/1e6 > p['max_frame_age_ms']:
                event(not_sent=ident.hex,reason='prewrite_frame_expired')
                raise ValueError('prewrite_frame_expired')
            submitted = True
            handle = wait(client.send_goal_async(goal,goal_uuid=UUID(uuid=list(ident.bytes))))
            if not handle.accepted:
                submitted=False
                raise ValueError('native_goal_rejected')
            result_future = handle.get_result_async()
            res = wait(result_future)
            s = res.result.final_state
            event(goal_id=s.goal_id,session=s.session_id,outcome=res.result.outcome,message=res.result.message,
                  write_started_ns=s.write_started_ns,write_finished_ns=s.write_finished_ns,
                  final_raw=s.position_raw,stop=s.stop_state)
            if (s.goal_id==ident.hex and s.session_id==driver and res.status in (5,6)):
                submitted = False
                raise RuntimeError(f"{name}: {res.result.outcome}: {res.result.message}")
            if (res.status!=4 or res.result.outcome!=('command_written' if pwm else 'target_observed')
                    or not s.command_written or s.session_id!=driver or s.goal_id!=ident.hex
                    or not 0<s.write_started_ns<=s.write_finished_ns
                    or (pwm and s.last_written_deg!=params['target_deg'])
                    or (not pwm and abs(s.position_raw-params['target_raw'])>tolerance[name])):
                raise ValueError('native_result_unconfirmed')
            if not pwm:
                confirmed_targets[name] = params['target_raw']
            floor=time.monotonic_ns()
        except BaseException:
            if submitted:
                f=stop.call_async(StopJoint.Request())
                end=time.monotonic()+1.5
                while not f.done() and time.monotonic()<end:
                    time.sleep(.02)
                m=state.get(name)
                event(stop_reply=str(f.result()) if f.done() else 'no_reply',
                      last_raw=m.position_raw if m else None,stop_state=m.stop_state if m else None)
                if result_future is not None:
                    deadline = time.monotonic()+1.5
                    while not result_future.done() and time.monotonic()<deadline:
                        time.sleep(.02)
                    if result_future.done() and result_future.exception() is None:
                        terminal = result_future.result()
                        original = terminal.result
                        event(terminal_goal=ident.hex,status=terminal.status,outcome=original.outcome,
                              message=original.message,raw=original.final_state.position_raw,
                              stop=original.final_state.stop_state)
            raise

    clients = {}
    try:
        # Complete ROS discovery before taking the exposure used to authorize a write.
        for name in (*JOINT_NAMES, 'gripper'):
            prefix = '/jetmax_hw/' + name
            pwm = name == 'gripper'
            client = ActionClient(node, SetGripperAngle if pwm else MoveServoRaw,
                                  prefix + ('/set_angle' if pwm else '/move'))
            stop = node.create_client(StopJoint, prefix + '/stop')
            clients[name] = (client, stop)
        for name, (client, stop) in clients.items():
            if not client.wait_for_server(timeout_sec=3) or not stop.wait_for_service(timeout_sec=3):
                raise ValueError('joint_endpoint_unavailable:'+name)
        # Discard frames acquired while action and stop endpoints were being discovered.
        floor = time.monotonic_ns()
        frame,_,raw=sample('opening',args.start_index)
        gripper = state['gripper']
        if (frame['exposure_pwm_deg'] == p['release_deg'] and gripper.command_written
                and gripper.session_id == driver and gripper.goal_id
                and gripper.last_written_deg == p['release_deg']
                and 0 < gripper.write_started_ns <= gripper.write_finished_ns):
            event(existing_open_goal=gripper.goal_id, session=driver,
                  write_finished_ns=gripper.write_finished_ns, target_deg=p['release_deg'])
        else:
            move('gripper',dict(target_deg=p['release_deg']),args.start_index)
        for _ in range(3):
            sample('baseline',args.start_index)
        for index in range(args.start_index, len(WAYPOINTS)):
            xyz = WAYPOINTS[index]
            written=set()
            while True:
                frame,route,raw=sample('travel',index)
                next_segment=None
                for port,params in route:
                    name=port.removesuffix('_move')
                    if not needs_command(name, params['target_raw'], raw):
                        continue
                    if name in written:
                        raise ValueError('joint_settle_unconfirmed:'+name)
                    next_segment=(name,params)
                    break
                if next_segment is None:
                    break
                name,params=next_segment
                move(name,params,index)
                written.add(name)
            for _ in range(3):
                _,_,raw=sample('arrival',index)
                if np.linalg.norm(planner.checked(raw)-xyz)>.008:
                    raise ValueError('tcp_settle_unconfirmed')
            waypoints_done+=1
        packet(sys.stdout.buffer,dict(result='passed',waypoints=waypoints_done))
    except Exception as exc:
        event(error=str(exc),waypoints=waypoints_done)
        packet(sys.stdout.buffer,dict(result='failed',reason=str(exc),waypoints=waypoints_done))
        raise
    finally:
        journal.close()
        rclpy.shutdown()
        thread.join(2)
        for client, stop in clients.values():
            client.destroy()
            node.destroy_client(stop)
        node.destroy_node()


if __name__=='__main__':
    cli=argparse.ArgumentParser()
    cli.add_argument('role',choices=('nano','station'))
    cli.add_argument('--profile',type=Path,required=True)
    cli.add_argument('--output',type=Path,required=True)
    cli.add_argument('--driver-config',type=Path)
    cli.add_argument('--reference', type=Path)
    cli.add_argument('--start-index', type=int, choices=range(len(WAYPOINTS)), default=0)
    cli.add_argument('--ssh')
    cli.add_argument('--remote-root')
    args=cli.parse_args()
    profile=json.loads(args.profile.read_text())['fixed_wrist']
    # This dedicated dry run uses Gemini alone even when a wrist is available.
    if profile.get("vision_mode") == "auto":
        profile = dict(profile, vision_mode="gemini_only")
    if (profile.get('mode')!='observe' or profile['vision_mode']!='gemini_only'
            or profile['driver_limits']['gripper']!=[10,83] or profile['release_deg']!=10):
        cli.error('requires the dedicated observe profile with 10–83 degree limits')
    if args.role=='nano' and not args.driver_config:
        cli.error('active driver YAML required')
    if args.role=='station' and not (args.ssh and args.remote_root and Path(args.remote_root).is_absolute()):
        cli.error('Nano SSH alias and absolute candidate root required')
    # The one-shot owner commissions only this process. On every exit the on-disk profile stays observe.
    planner=Planner(dict(profile,mode="commissioned"))
    args.output.mkdir(parents=True,exist_ok=False)
    (nano if args.role=='nano' else station)(args,planner)
