"""Bounded planar control using measured odometry in the configured frame."""
import math
import time


def number(value):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError("invalid_measured_number")
    return value


def pose(odom):
    q = odom["orientation"]
    if abs(sum(number(q[key])**2 for key in ("x","y","z","w")) - 1) > .01:
        raise ValueError("invalid_odometry_orientation")
    yaw = math.atan2(2*(q["w"]*q["z"]+q["x"]*q["y"]), 1-2*(q["y"]**2+q["z"]**2))
    return number(odom["position_m"]["x"]), number(odom["position_m"]["y"]), yaw


def rotate(x, y, angle):
    c, s = math.cos(angle), math.sin(angle)
    return c*x-s*y, s*x+c*y


def mecanum_wheel_rates(vx, vy, wz, profile):
    radius, half_span = number(profile["wheel_radius_m"]), number(profile["half_span_m"])
    if min(radius,half_span) <= 0:
        raise ValueError("invalid_mecanum_geometry")
    return tuple(v/radius for v in (vx-vy-half_span*wz,vx+vy+half_span*wz,
                                     vx+vy-half_span*wz,vx-vy+half_span*wz))


def relative_twist(start, current, params, limits):
    dx,dy = rotate(params["dx_m"],params["dy_m"],start[2])
    x,y = rotate(start[0]+dx-current[0],start[1]+dy-current[1],-current[2])
    error = math.remainder(start[2]+params["dyaw_rad"]-current[2],2*math.pi)
    if math.hypot(x,y)<=limits["xy_tolerance_m"] and abs(error)<=limits["yaw_tolerance_rad"]:
        return None
    scale = min(1, min(params["max_speed_mps"],limits["max_speed_mps"])/max(math.hypot(x,y),1e-12))
    return x*scale, y*scale, max(-limits["max_yaw_rate"],min(error,limits["max_yaw_rate"]))


def stow_check(reading, profile, observations):
    if profile.get("load") != "unloaded":
        raise ValueError("payload_travel_unverified")
    for joint in ("arm_base","arm_shoulder","arm_elbow"):
        port = "joint_"+joint.removeprefix("arm_")
        observations.check_source(reading,port,max_age_ms=200)
        state = reading.snapshot["joints"][joint]
        value = state["position_raw"]
        limits = (profile.get("stowed_raw_windows") or {}).get(joint)
        if not isinstance(limits,list) or len(limits)!=2:
            raise ValueError("stow_window_missing:"+joint)
        if (state.get("phase") != "idle" or value.get("state")!="measured" or
                not number(limits[0])<=number(value["value"])<=number(limits[1])):
            raise ValueError("arm_not_stowed_or_turret_unlocked")


def chassis_sample(job):
    reading = job.read()
    profile = job.profile
    stow_check(reading, profile, job.observations)
    if "trusted_obstacle_stop" in job.access["catalog"].actions[job.command["action_id"]]["preconditions"]:
        condition = reading.snapshot.get("conditions", {}).get("trusted_obstacle_stop", {})
        if condition.get("value") is not True or not condition.get("source"):
            raise ValueError("obstacle_stop_unavailable")
        job.observations.check_source(reading, condition["source"], max_age_ms=200)
    job.observations.check_source(reading,"odom",max_age_ms=200)
    odom = reading.snapshot["chassis"]["odom"]
    if (odom.get("child_frame_id")!="base_link" or odom.get("frame_id")!=profile["chassis"]["odom_frame"]):
        raise ValueError("odometry_frame_mismatch")
    return odom,reading.receipts["odom"]


def limits_for(job):
    limits = job.profile.get("chassis")
    if not isinstance(limits,dict):
        raise ValueError("chassis_calibration_missing")
    for key in ("max_speed_mps","max_yaw_rate","xy_tolerance_m","yaw_tolerance_rad",
                "stopped_mps","stopped_radps","stop_window_ms"):
        if number(limits.get(key))<=0:
            raise ValueError("invalid_chassis_calibration:"+key)
    return limits


def prove_stopped(job, fence, limits):
    first = None
    while time.monotonic_ns()<job.deadline:
        odom,stamp = chassis_sample(job)
        if stamp>=fence and math.hypot(odom["vx_mps"],odom["vy_mps"])<=limits["stopped_mps"] and abs(odom["wz_radps"])<=limits["stopped_radps"]:
            if first is None:
                first=stamp
            if stamp-first>=limits["stop_window_ms"]*1e6:
                return stamp
        else:
            first=None
        time.sleep(.025)
    raise ValueError("stop_unconfirmed")


def execute_navigation(job, action, params):
    limits=limits_for(job)
    odom,_=chassis_sample(job)
    if action=="dock_station":
        raise ValueError("b07_docking_interface_unresolved")
    origin = pose(odom)
    velocity_matches = None
    nav_feedback = []
    if action=="navigate_to_pose":
        feedback = None
        if params["frame_id"] != odom["frame_id"]:
            if not callable(getattr(job.client("nav2_navigate_to_pose"), "take_feedback", None)):
                raise ValueError("trusted_goal_frame_pose_missing")
            def feedback(sample):
                # The scoped SDK supplies the receipt time for this particular goal.
                current = sample["feedback"].current_pose
                stamp = sample["received_monotonic_ns"]
                if current.header.frame_id == params["frame_id"] and type(stamp) is int:
                    p, q = current.pose.position, current.pose.orientation
                    xy_yaw = pose(dict(position_m=dict(x=p.x,y=p.y),
                                       orientation=dict(x=q.x,y=q.y,z=q.z,w=q.w)))
                    nav_feedback[:] = [(stamp, xy_yaw)]
        reading=job.read()
        job.observations.check_source(reading,"nav2_active")
        if reading.snapshot["navigation"]["nav2_active"] is not True:
            raise ValueError("nav2_inactive")
        goal=job.client("nav2_navigate_to_pose").new_goal()
        goal.pose.header.frame_id=params["frame_id"]
        goal.pose.pose.position.x=params["x_m"]
        goal.pose.pose.position.y=params["y_m"]
        goal.pose.pose.orientation.z=math.sin(params["yaw_rad"]/2)
        goal.pose.pose.orientation.w=math.cos(params["yaw_rad"]/2)
        job.segment("nav2_navigate_to_pose",goal,monitor=lambda:chassis_sample(job),feedback=feedback)
    else:
        start=pose(odom)
        end=time.monotonic_ns()+params.get("duration_ms",params.get("timeout_ms",0))*1_000_000
        if action=="mecanum_move_velocity":
            requested=(params["vx_mps"],params["vy_mps"],params["wz_rps"])
            if (params["require_odom_feedback"] is not True or math.hypot(*requested[:2])>limits["max_speed_mps"]
                    or abs(requested[2])>limits["max_yaw_rate"]):
                raise ValueError("chassis_limits_exceeded")
        reached=False
        try:
            while time.monotonic_ns()<end:
                job.check()
                odom,_=chassis_sample(job)
                if action=="mecanum_move_velocity":
                    tol = job.profile.get("mecanum_base",{}).get("motion_tolerance")
                    if type(tol) in (int,float) and tol >= 0:
                        measured=(odom["vx_mps"],odom["vy_mps"],odom["wz_radps"])
                        velocity_matches = all(abs(number(v)-target)<=tol for v,target in zip(measured,requested))
                twist=requested if action=="mecanum_move_velocity" else relative_twist(start,pose(odom),params,limits)
                if twist is None:
                    reached=True
                    break
                job.velocity(twist)
                time.sleep(.04)
        finally:
            job.velocity((0.,0.,0.),stop=True)
        if action=="mecanum_move_relative" and not reached:
            raise ValueError("relative_pose_unreached")
    fence=time.monotonic_ns()
    if action=="navigate_to_pose" and params["frame_id"] != odom["frame_id"]:
        if not nav_feedback or not 0 <= fence-nav_feedback[0][0] <= 200_000_000:
            raise ValueError("fresh_nav2_pose_required")

    stopped=prove_stopped(job,fence,limits)
    stopped_odom,_ = chassis_sample(job)
    final = pose(stopped_odom)
    if action == "navigate_to_pose":
        travel = rotation = 0.
        if params["frame_id"] != stopped_odom["frame_id"]:
            stamp, final = nav_feedback[0]
            elapsed = max(0.,(stopped-stamp)/1e9)
            travel = elapsed*number(limits["max_speed_mps"])
            rotation = elapsed*number(limits["max_yaw_rate"])
        reached = (math.hypot(final[0]-params["x_m"],final[1]-params["y_m"]) + travel <= params["xy_tolerance_m"]
                   and abs(math.remainder(final[2]-params["yaw_rad"],2*math.pi)) + rotation <= params["yaw_tolerance_rad"])
        if not reached:
            raise ValueError("navigation_pose_unreached")
    if action == "mecanum_move_relative":
        velocity_matches = relative_twist(origin,final,params,limits) is None
        if not velocity_matches:
            raise ValueError("relative_pose_unreached")
    job.check()
    job.record_stop(stopped)
    return dict(stop_observed=True, stopped_monotonic_ns=stopped, nav_goal_reached=action=="navigate_to_pose",
                measured_motion_matches=velocity_matches,verification_sources=["odom"])
