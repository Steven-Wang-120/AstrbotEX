"""Local measured pick. A PWM receipt is not proof of a load."""
import time

import numpy as np

from . import digest
from .kinematics import JOINT_NAMES
from .planner import array


def plan(planner, raw, waypoints):
    # Freeze each leg once. Never restart at the first axis after a nonzero residual.
    current = list(raw)
    legs = []
    for phase, xyz in waypoints:
        route = planner.route(current, xyz)
        legs.append((phase, xyz, route))
        for port, goal in route:
            current[JOINT_NAMES.index(port.removesuffix("_move"))] = goal["target_raw"]
    return legs


def travel(owner, job, sample, legs):
    p = owner.p
    base, wrist, raw = sample
    for phase, xyz, route in legs:
        for port, goal in route:
            i = JOINT_NAMES.index(port.removesuffix("_move"))
            tolerance = p["axis_tolerance_raw"][i]
            if abs(raw[i] - goal["target_raw"]) <= tolerance:
                continue
            # Validate the planned segment from measured (rather than ideal) start.
            owner.planner.check_segment(raw, i, goal["target_raw"])
            base, wrist, raw = owner.send(job, phase, port, goal, (base, wrist))
            if abs(raw[i] - goal["target_raw"]) > tolerance:
                raise ValueError("joint_settle_unconfirmed")
        if np.linalg.norm(owner.planner.checked(raw) - xyz) > p["pad_overlap_margin_m"]:
            raise ValueError("tcp_settle_unconfirmed")
    return base, wrist, raw


def below(base, center, tolerance):
    # One presence check at pickup. IDs may change as the camera travels.
    matches = [o for o in base["objects"] if o.get("role") == "target" and "center_m" in o
               and np.linalg.norm(array(o["center_m"], (3,)) - center) <= tolerance]
    if len(matches) != 1:
        raise ValueError("pickup_empty_or_ambiguous")
    return matches[0]


def execute(owner, job, name, params):
    if name not in ("approach", "grasp", "place"):
        raise ValueError("fixed_wrist_action_unavailable")
    p = owner.p
    frames = owner.initial.snapshot["fixed_wrist"]
    initial = frames["camera1"]
    owner.driver = initial["driver"]
    owner.hash = digest(p)
    owner.epochs = [frames[k]["identity"]["source_epoch"] for k in owner.cameras]
    key = (tuple(job.access["scope"]), owner.initial.session)
    ticket = owner.handoffs.get(key)
    context = dict(driver=owner.driver, epochs=owner.epochs, profile=owner.hash,
                   generation=owner.initial.generation)
    if ticket and any(ticket.get(k) != v for k, v in context.items()):
        raise ValueError("handoff_session_changed")
    if ticket and ticket["stage"] == "grasp" and name != "place":
        raise ValueError("return_held_object_first")
    if name == "place":
        if not ticket or ticket["stage"] != "grasp":
            raise ValueError("missing_measured_handoff")
        if (params.get("destination_region_ref") != p["fixture_id"] or "destination_pose" in params
                or params.get("release_deg") != p["release_deg"]):
            raise ValueError("destination_not_surveyed")
        sample = owner.sample(job)
        if owner.last_pwm != ticket["pwm"]:
            raise ValueError("handoff_pwm_changed")
        route = plan(owner.planner, sample[2], [("return_to_support", ticket["pose"])])
        base, wrist, raw = travel(owner, job, sample, route)
        owner.handoffs.pop(key)
        owner.send(job, "release", "gripper_move", dict(target_deg=p["release_deg"]), (base, wrist))
        return dict(release_command_written=True, release_verified=False, segments=owner.events)

    matches = [o for o in initial["objects"] if o.get("role") == "target"
               and o["target_ref"] == params["target_ref"]]
    if len(matches) != 1:
        raise ValueError("bound_target_mismatch")
    item = matches[0]
    center = array(item["center_m"], (3,))
    width = float(item["projected_width_m"]) * 1000
    limit = p["pad_overlap_margin_m"]
    if not 0 < width <= owner.planner.command_width(p["release_deg"]) - 2000 * limit:
        raise ValueError("object_wider_than_gripper")
    # Check reach and the mechanical aperture before moving even the first axis.
    angle = round(owner.planner.close_angle(width))
    cap = min(p["max_pwm_close_deg"], p["driver_limits"]["gripper"][1],
              params.get("target_grip_deg", p["max_pwm_close_deg"]))
    if not p["release_deg"] < angle <= cap:
        raise ValueError("gap_outside_calibration")
    resume = name == "grasp" and ticket is not None and ticket["stage"] == "approach"
    sample = owner.sample(job, preopen=not resume)
    if resume:
        if (np.linalg.norm(center - ticket["pose"]) > limit
                or np.linalg.norm(owner.planner.checked(sample[2]) - ticket["pose"]) > limit
                or owner.last_pwm != p["release_deg"]):
            raise ValueError("approach_pose_changed")
        center = ticket["pose"]
    approach = [] if resume else [
        ("pregrasp", center + [0, 0, params.get("clearance_m", p["preview_clearance_m"])]),
        ("descend", center),
    ]
    lift = [] if name == "approach" else [
        ("prelift", center + [0, 0, p["prelift_m"]]),
        ("lift", center + [0, 0, p["lift_m"]]),
    ]
    route = plan(owner.planner, sample[2], approach + lift)
    owner.handoffs.pop(key, None)
    if not resume:
        sample = owner.send(job, "preopen", "gripper_move",
                            dict(target_deg=p["release_deg"]), sample[:2])
    sample = travel(owner, job, sample, route[:len(approach)])
    if name == "approach":
        owner.handoffs[key] = dict(context, stage=name, pose=center)
        return dict(approach_pose_measured=True, segments=owner.events)
    owner.pressure_end = time.monotonic_ns() + int(p["pressure_timeout_s"] * 1e9)
    sample = owner.send(job, "close", "gripper_move", dict(target_deg=angle), sample[:2])
    contact = below(sample[0], owner.planner.checked(sample[2]), limit).get("pad_contact")
    if contact is False:
        raise ValueError("visible_pad_gap")
    if contact is True and angle < cap:
        angle = min(cap, angle + p["contact_extra_deg"])
        sample = owner.send(job, "preload", "gripper_move", dict(target_deg=angle), sample[:2])
    travel(owner, job, sample, route[len(approach):])
    end = time.monotonic() + p["hold_s"]
    while time.monotonic() < end:
        job.check()
        owner.guard()
        job.canceled.wait(min(.05, max(0., end - time.monotonic())))
    owner.handoffs[key] = dict(context, stage=name, pose=center, pwm=angle)
    return dict(segments=owner.events, object_present_before_lift=True, pad_contact=contact,
                gripper_command_written=True, lift_completed=True, grasp_assumed=True,
                grasp_verified=False, hold_s=p["hold_s"])
