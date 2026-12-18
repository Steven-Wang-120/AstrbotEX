"""Single-step parameter binding. This module has no dispatch or ROS client."""
import copy
import math

from astrbot_ex.core.decision.backends.openai_json import BindingError
from .models import ObservationUnavailable
from .assets import image_budget, prepare_images
from .viewpoints import policy_reference_valid, viewpoint_ids
from .models import StepProblem, binding_result
from .vlm_semantics import (check_named_joint, check_step_text, fields_and_units, ground_params, model_summary,
                            prompt_messages, relative_instruction, resolve_object)


def _object(fields):
    return {"type": "object", "properties": fields, "required": list(fields), "additionalProperties": False}


def _binding_schema(actions):
    choices = []
    for key, entry in actions.items():
        schemas = [entry["schema"]]
        if entry["units"] == {"target_raw":"raw", "duration_ms":"ms"}:
            schemas.append(_object({"delta_raw":{"type":"integer"}, "duration_ms":{"type":"integer"}}))
        choices.append(_object({"action_id":{"type":"string", "enum":[key]},
                                "params":schemas[0] if len(schemas) == 1 else {"anyOf":schemas}}))
    return _object({"state":{"type":"string","enum":["candidate","need_intent","wait_observation","unsupported"]},
                    "action":{"anyOf":[*choices, {"type":"null"}]}})


def _finite(value):
    return type(value) in (int, float) and math.isfinite(value)


class JetMaxBinder:
    def __init__(self, registry, backend, *, asset_store=None):
        self.catalog = registry
        self.backend = backend
        self.observations = asset_store

    def _identity(self, reading, epoch):
        if self.backend.epoch != epoch or not self.backend.supports_instruction_input():
            raise StepProblem("rejected", "backend_epoch_or_mode_invalid")
        if reading is None:
            raise StepProblem("wait_observation", "reading_missing")
        versions = reading.as_dict().get("policy", {}).get("versions")
        if versions is not None and self.catalog.versions != versions:
            raise StepProblem("rejected", "reading_versions_mismatch")

    def _current(self, reading, sources, target_refs=()):
        if self.observations is None:
            raise StepProblem("wait_observation", "observation_provider_missing")
        self.observations.validate_current(reading, required_sources=sorted(sources),
                                           max_age_ms=reading.as_dict().get("policy", {}).get("max_age_ms"),
                                           **({"target_refs":target_refs} if target_refs else {}))

    def _request(self, reading, epoch, payload, instruction, schema):
        if getattr(self.backend, "structured_only", False):
            raise StepProblem("unsupported", "structured_action_required")
        if not callable(getattr(self.backend, "request_step_json", None)):
            raise StepProblem("unsupported", "jetmax_step_json_required")
        data = reading.as_dict()
        lost = data.get("missing_images", {})
        if any(why != "no_fresh_rgb" for why in lost.values()):
            raise StepProblem("wait_observation", "invalid_or_over_budget_image")
        profile = self.catalog.profile or {}
        required_cameras = profile.get("vlm_required_cameras", [])
        if (not isinstance(required_cameras, list) or
                any(camera not in ("camera1", "camera2") for camera in required_cameras)):
            raise StepProblem("rejected", "invalid_required_cameras")
        if not set(required_cameras) <= reading.assets.keys():
            raise StepProblem("wait_observation", "required_image_missing")
        budget = image_budget(profile)
        parts, refs = prepare_images(reading, self.observations, budget)
        if getattr(self.backend, "require_image", False) and not parts:
            raise StepProblem("wait_observation", "required_image_missing")
        sources = set(data.get("policy", {}).get("required_sources", []))
        sources.update((data.get("after_terminal") or {}).get("eligible_sources", []))
        sources.update("camera" if ref["camera_id"] == "camera1" else "camera2" for ref in refs)

        def check():
            self._identity(reading, epoch)
            if sources and any(reading.snapshot.get("sources", {}).get(port, {}).get("sensor_origin")
                               != profile.get("sensor_origin") for port in sources):
                raise StepProblem("wait_observation", "sensor_origin_mismatch")
            self._current(reading, sources)
        check()
        messages = prompt_messages(instruction, dict(payload,
                                                    observation=model_summary(reading.snapshot)), parts)
        reply = self.backend.request_step_json(messages, schema, epoch=epoch,
                                                 max_request_bytes=budget["max_request_bytes"], check_frame=check)
        check()
        return reply, refs

    def bind(self, step_text, reading, *, structured_action=None, expected_epoch=None, refresh_absolute=None):
        epoch = self.backend.epoch if expected_epoch is None else expected_epoch
        action_id = None
        try:
            self._identity(reading, epoch)
            if not isinstance(step_text, str) or not 0 < len(step_text.strip()) <= 4096:
                raise StepProblem("need_intent", "single_step_text_required")
            check_step_text(step_text)
            actions = self.catalog.actions
            selection = None
            if (structured_action is None and refresh_absolute is None
                    and (self.catalog.profile or {}).get("fixed_wrist", {}).get("target_geometry") == "rgbd"
                    and (getattr(self.backend, "structured_only", False)
                         or (callable(getattr(self.backend, "request_step_json", None))
                             and reading.snapshot.get("fixed_wrist", {}).get("camera1", {}).get("validated_exposure")))):
                from .pick_target import select_action
                selection = select_action(self, step_text, reading, epoch)
                if selection:
                    reading, candidate, refs = selection
                    self.selected_reading = reading
            if (not selection and structured_action is None and getattr(self.backend, "structured_only", False)
                    and "fixed_wrist" in (self.catalog.profile or {})):
                profile = self.catalog.profile
                region = profile["fixed_wrist"].get("fixture_id")
                phrases = {} if profile["fixed_wrist"].get("target_geometry") == "rgbd" else {
                    "接近基座相机的方块": "approach", "抓取基座相机的方块": "grasp"}
                if region:
                    phrases["放回 " + region] = "place"
                stage = phrases.get(step_text.strip())
                if not stage:
                    raise StepProblem("need_intent", "unknown_fixed_wrist_instruction")
                aid = "jetmax_basic_actions." + stage + ".v1"
                params = dict(profile.get("action_defaults", {}).get(aid, {}))
                if stage == "place":
                    params["destination_region_ref"] = region
                else:
                    front = reading.snapshot.get("cameras", {}).get("camera1", {})
                    matches = [obj for obj in front.get("objects", []) if obj.get("label") == "方块"]
                    if len(matches) != 1:
                        raise StepProblem("need_intent" if matches else "wait_observation", "unique_block_required")
                    params["target_ref"] = matches[0]["target_ref"]
                structured_action = {"action_id": aid, "params": params}
            if selection:
                pass  # Candidate is bound to local defaults and a revalidated measured object.
            elif structured_action is not None:
                if not getattr(self.backend, "structured_only", False):
                    raise StepProblem("rejected", "structured_backend_required")
                candidate, refs = structured_action, [{"source":"structured_action"}]
            else:
                fields = ("action_id", "schema", "units", "preconditions", "manifest_verified")
                projection = [{field: entry[field] for field in fields} for entry in actions.values()]
                instruction = (self.catalog.prompt + "\nPropose only the current single step. Return state=candidate "
                               "and action={action_id,params}, or state=need_intent/wait_observation/unsupported "
                               "and action=null. For a relative raw arm movement use delta_raw, never compute "
                               "target_raw. Do not infer missing numbers or destinations.")
                reply, refs = self._request(reading, epoch, {"step_text":step_text, "catalog":projection},
                                            instruction, _binding_schema(actions))
                if not isinstance(reply, dict) or set(reply) != {"state", "action"}:
                    raise StepProblem("rejected", "invalid_binding_response")
                if reply["state"] in ("wait_observation", "need_intent", "unsupported") and reply["action"] is None:
                    raise StepProblem(reply["state"], "no_grounded_candidate")
                if reply["state"] != "candidate":
                    raise StepProblem("rejected", "invalid_binding_response")
                candidate = reply["action"]
            if not isinstance(candidate, dict) or set(candidate) != {"action_id", "params"}:
                raise StepProblem("rejected", "invalid_action_envelope")
            action_id = candidate["action_id"]
            if not isinstance(action_id, str) or action_id not in actions:
                raise StepProblem("unsupported", "unknown_action")
            entry = actions[action_id]
            if (not selection and structured_action is None
                    and (self.catalog.profile or {}).get("fixed_wrist", {}).get("target_geometry") == "rgbd"
                    and action_id in {"jetmax_basic_actions." + key + ".v1" for key in ("approach", "grasp", "place")}):
                raise StepProblem("need_intent", "explicit_scene_decision_required")
            params = candidate["params"]
            if not isinstance(params, dict):
                raise StepProblem("rejected", "invalid_action_params")
            if ("destination_pose" in entry["units"] and not any(
                    params.get(key) for key in ("destination_pose", "destination_region_ref"))):
                raise StepProblem("need_intent", "missing_destination")
            if entry["owner_plugin"] == "jetmax_basic_actions" and not (self.catalog.profile or {}).get("vision_annotations_ready"):
                raise StepProblem("unsupported", "vision_annotations_pending")
            if not entry["manifest_verified"]:
                raise StepProblem("unsupported" if entry["manifest_reason"] == "owner_manifest_missing" else "rejected",
                                  entry["manifest_reason"])
            if structured_action is None and not selection:
                check_named_joint(step_text, entry)
                defaults = (self.catalog.profile or {}).get("action_defaults", {}).get(action_id, {})
                refs.extend(ground_params(step_text, params, dict(entry["units"], delta_raw="raw"), defaults))
            if refresh_absolute is not None:
                reading = refresh_absolute(entry, params)
            params, more_refs = self._validate(entry, copy.deepcopy(params), reading, step_text if structured_action is None and not selection else None)
            self._identity(reading, epoch)
            result = binding_result(self.catalog, reading, "bound", action_id=action_id,
                                    params=params, evidence=[*refs, *more_refs])
            result["step_text"] = step_text
            return result
        except StepProblem as exc:
            return binding_result(self.catalog, reading, exc.state, exc.reason, action_id)
        except ObservationUnavailable as exc:
            return binding_result(self.catalog, reading, "wait_observation", str(exc), action_id)
        except BindingError as exc:
            return binding_result(self.catalog, reading, "rejected", exc.code, action_id)
        except (TypeError, ValueError, KeyError, OverflowError):
            return binding_result(self.catalog, reading, "rejected", "invalid_schema_or_observation", action_id)

    def _validate(self, entry, params, reading, text):
        action_id = entry["action_id"]
        profile = self.catalog.profile or {}
        snapshot = reading.snapshot
        need = set(entry["preconditions"])
        if (profile.get("fixed_wrist", {}).get("target_geometry") == "rgbd"
                and entry["owner_plugin"] == "jetmax_basic_actions"):
            # Onboard grasp includes approach. The owner checks the selected 3-D
            # point, plans the lift and verifies presence before lifting. A place
            # needs the live grasp ticket and a newly checked return route.
            if action_id == "jetmax_basic_actions.grasp.v1":
                need -= {"same_target_aligned", "validated_lift_path"}
                need.add("calibrated_workspace")
            elif action_id == "jetmax_basic_actions.place.v1":
                need -= {"held_object_evidence", "validated_release_path"}
                sources_for_place = snapshot.get("fixed_wrist", {}).get("camera1")
                if not sources_for_place or not sources_for_place.get("validated_exposure"):
                    raise StepProblem("wait_observation", "exposure_unavailable")
        data = reading.as_dict()
        sources = set(data.get("policy", {}).get("required_sources", []))
        refs = []
        if "fresh_joint_state" in need:
            name = entry["resources"][0].split(".")[-1]
            port = "joint_" + name.removeprefix("arm_")
            sources.add(port)
            joint = snapshot.get("joints", {}).get(name) or {}
            if (joint.get("abi_status") != "fields_valid" or not joint.get("session_id") or
                    joint.get("source_epoch") is None or joint.get("sensor_origin") != profile.get("sensor_origin")):
                raise StepProblem("wait_observation", "missing_joint_identity_or_profile_origin")
            if "target_raw" in entry["units"]:
                if "delta_raw" in params:
                    delta = params.pop("delta_raw")
                    if ("target_raw" in params or type(delta) is not int or
                            text is not None and not relative_instruction(text)):
                        raise StepProblem("need_intent", "ambiguous_raw_mode")
                    measured = joint.get("position_raw") or {}
                    if (not joint.get("source_feedback_valid") or joint.get("feedback_valid") is not True or
                            measured.get("state") != "measured" or measured.get("unit") != "raw" or
                            type(measured.get("value")) is not int):
                        raise StepProblem("wait_observation", "fresh_measured_raw_required")
                    params["target_raw"] = measured["value"] + delta
                    refs.append({"field":"target_raw","source":port,"measured_raw":measured["value"],"delta_raw":delta})
                elif text and relative_instruction(text):
                    raise StepProblem("need_intent", "explicit_delta_raw_required")
            if params.get("mode") == "delta" and text and not relative_instruction(text):
                raise StepProblem("need_intent", "ambiguous_gripper_mode")
            if params.get("mode") == "absolute" and text and relative_instruction(text):
                raise StepProblem("need_intent", "ambiguous_gripper_mode")
        self.catalog.validate(action_id, params)
        self._limits(profile, entry, params)
        defaults = profile.get("action_defaults", {}).get(action_id, {})
        if "release_deg" in params and defaults.get("release_deg") != params["release_deg"]:
            raise StepProblem("rejected", "configured_release_angle_required")
        if "lift_profile_ref" in params and params["lift_profile_ref"] not in profile.get("lift_profiles", {}):
            raise StepProblem("rejected", "unknown_lift_profile")
        if "target_ref" in params:
            target = resolve_object(snapshot, params["target_ref"], text)
            camera = params["target_ref"]["camera_id"]
            sources.add("yolo_json" if camera == "camera1" else "yolo2_json")
            depth = target.get("camera_position_m") or {}
            if "depth_valid" in need and (depth.get("valid") is not True or
                    not all(_finite(depth.get(k)) for k in ("x_m","y_m","z_m"))):
                raise StepProblem("wait_observation", "valid_depth_required")
        if "fresh_vision" in need:
            valid = [p for p in ("yolo_json", "yolo2_json") if snapshot.get("sources", {}).get(p, {}).get("status") == "ok"]
            if not valid:
                raise StepProblem("wait_observation", "fresh_vision_required")
            sources.add(valid[0])
        if "chassis_odom_fresh" in need:
            if snapshot.get("chassis", {}).get("chassis_odom_fresh") is not True:
                raise StepProblem("wait_observation", "fresh_odometry_required")
            sources.add("odom")
        if "nav2_active" in need:
            if snapshot.get("navigation", {}).get("nav2_active") is not True:
                raise StepProblem("wait_observation", "nav2_inactive")
            sources.add("nav2_active")
        if "configured_viewpoint_sequence" in need:
            try:
                viewpoint_ids(profile, params["scan_viewpoints_ref"])
            except ValueError as exc:
                raise StepProblem("rejected", "unknown_viewpoint_sequence") from exc
        if "calibrated_workspace" in need and not profile.get("calibrated_workspace"):
            raise StepProblem("rejected", "workspace_uncalibrated")
        checked = {"fresh_joint_state", "calibrated_range", "fresh_vision", "same_target_fresh", "depth_valid",
                   "configured_viewpoint_sequence", "calibrated_workspace", "chassis_odom_fresh",
                   "nav2_active", "explicit_destination", "fresh_observation_if_after_chassis_stop",
                   "clearance_in_profile", "configured_lift_profile", "grip_angle_in_profile", "approved_release_angle"}
        if entry["owner_plugin"] == "jetmax_navigation":
            from .navigation import stow_check
            try:
                stow_check(reading, profile, self.observations)
            except (ValueError, KeyError, ObservationUnavailable) as exc:
                raise StepProblem("wait_observation", str(exc)) from exc
            sources.update(("joint_base","joint_shoulder","joint_elbow"))
            checked.update(("arm_base_locked","arm_stowed_safe_pose","payload_travel_verified_if_holding"))
        for condition in sorted(need - checked):
            # B07 owns these measurements; a missing evidence producer leaves the action blocked.
            predicate = snapshot.get("conditions", {}).get(condition)
            if not isinstance(predicate, dict) or predicate.get("value") is not True or not predicate.get("source"):
                raise StepProblem("wait_observation", "precondition_unavailable:" + condition)
            sources.add(predicate["source"])
        policy = data.get("policy", {})
        if "fresh_observation_if_after_chassis_stop" in need and "after_chassis_stop_ns" in policy:
            fence = policy["after_chassis_stop_ns"]
            work_camera = profile.get("workspace_camera_id", "camera1")
            if work_camera not in ("camera1", "camera2") or work_camera not in reading.assets:
                raise StepProblem("wait_observation", "post_stop_workspace_image_required")
            sources.add("camera" if work_camera == "camera1" else "camera2")
            required_joints = {"jetmax.arm_base":"joint_base", "jetmax.arm_shoulder":"joint_shoulder",
                               "jetmax.arm_elbow":"joint_elbow", "jetmax.gripper":"joint_gripper"}
            sources.update(required_joints[r] for r in entry["resources"] if r in required_joints)
            times = data["received_monotonic_ns"]
            if (policy.get("stop_observed") is not True or type(fence) is not int or fence < 0
                    or not sources
                    or any(type(times.get(port)) is not int or times[port] < fence for port in sources)):
                raise StepProblem("wait_observation", "post_stop_observation_required")
            for resource in entry["resources"]:
                if resource not in required_joints or resource == "jetmax.gripper":
                    continue
                measured = snapshot.get("joints", {}).get(resource.split(".")[-1], {})
                measured_ns = measured.get("estimated_receipt_monotonic_ns")
                if type(measured_ns) is not int or measured_ns < fence:
                    raise StepProblem("wait_observation", "post_stop_joint_measurement_required")
        origins = {snapshot.get("sources", {}).get(port, {}).get("sensor_origin") for port in sources}
        if origins and (len(origins) != 1 or profile.get("sensor_origin") not in origins or None in origins):
            raise StepProblem("wait_observation", "sensor_origin_mismatch")
        self._current(reading, sources, [params["target_ref"]] if "target_ref" in params else [])
        return params, refs

    @staticmethod
    def _limits(profile, entry, params):
        ranges = profile.get("action_limits", {}).get(entry["action_id"], {})
        for field, value, unit in fields_and_units(params, entry["units"]):
            if type(value) not in (int, float):
                continue
            limits = ranges.get(field)
            if not isinstance(limits, list) or len(limits) != 2 or not all(_finite(n) for n in limits):
                raise StepProblem("rejected", "profile_range_unavailable:" + field)
            if not _finite(value) or not limits[0] <= value <= limits[1]:
                raise StepProblem("rejected", "outside_profile_range:" + field)

    def verify_step(self, action_id, reading, *, numeric_evidence, expected_epoch=None, binding=None):
        """Combine trusted B06 numeric checks with a semantic reading of this posterior reading only."""
        epoch = self.backend.epoch if expected_epoch is None else expected_epoch
        result = {"verdict":"unknown", "reason":None, "versions":self.catalog.versions, "evidence_refs":[],
                  "terminal_event_id":(reading.after_terminal or {}).get("terminal_event_id")}
        try:
            self._identity(reading, epoch)
            if not reading.as_dict().get("after_terminal"):
                raise StepProblem("wait_observation", "posterior_reading_required")
            entry = self.catalog.actions[action_id]
            policy = entry["success_policy"]
            if (not isinstance(binding, dict) or binding.get("state") != "bound" or
                    binding.get("action_id") != action_id or binding.get("versions") != self.catalog.versions or
                    not isinstance(binding.get("params"), dict)):
                raise StepProblem("wait_observation", "verified_binding_required")
            self.catalog.validate(action_id, binding["params"])
            refs = policy["profile_refs"]
            if (not entry["manifest_verified"] or not refs or any(not policy_reference_valid(
                    self.catalog.profile or {}, ref, binding["params"]) for ref in refs)):
                raise StepProblem("wait_observation", "success_policy_unavailable")
            checks = numeric_evidence
            if (not isinstance(checks, dict) or checks.get("terminal_event_id") != result["terminal_event_id"] or
                    not isinstance(checks.get("checks"), dict)):
                raise StepProblem("wait_observation", "posterior_checks_missing")
            checked = checks["checks"]
            for key in policy["required_evidence"]:
                if type(checked.get(key)) is not bool:
                    raise StepProblem("wait_observation", "missing_evidence:" + key)
            if not all(checked[k] for k in policy["required_evidence"]):
                result.update(verdict="fail", reason="numeric_policy_failed",
                              evidence_refs=[{"terminal_event_id":result["terminal_event_id"], "checks":policy["required_evidence"]}])
                return result
            payload = {"action_id":action_id, "step_text":binding.get("step_text"), "bound_params":binding["params"],
                       "policy_id":policy["policy_id"],
                       "required_evidence":policy["required_evidence"], "checks":{k:checked[k] for k in policy["required_evidence"]}}
            reply, images = self._request(reading, epoch, payload,
                "Independently verify the current step from the supplied posterior evidence. Return JSON. "
                "Use unknown for any inconclusive or missing evidence. Never infer physical success from a command.",
                _object({"verdict":{"type":"string","enum":["pass","fail","unknown"]}}))
            if not isinstance(reply, dict) or set(reply) != {"verdict"} or reply["verdict"] not in ("pass","fail","unknown"):
                raise StepProblem("rejected", "invalid_verification_reply")
            result.update(verdict=reply["verdict"], reason="semantic_" + reply["verdict"],
                          evidence_refs=[{"terminal_event_id":result["terminal_event_id"],"checks":policy["required_evidence"]},*images])
        except (StepProblem, ObservationUnavailable, BindingError, ValueError, KeyError, TypeError) as exc:
            result["reason"] = str(exc)
        return result
