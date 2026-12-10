"""Bounded candidate probe on the Nano, with only the sensor plugin enabled."""

import argparse
import json
import os
import time
from pathlib import Path

from astrbot_ex.core.api_server import build_server


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--seconds", type=float, default=10)
    p.add_argument("output", type=Path)
    args = p.parse_args()
    os.umask(0o077)
    server = build_server("127.0.0.1", 0, 20)
    try:
        if server.decision_service.mode != "disabled":
            raise RuntimeError("expected_disabled_decision_service")
        motion = {"jetmax_basic_actions", "jetmax_joint", "jetmax_navigation"}
        if any(
            rec.enabled
            for key, rec in server.local_plugins.records.items()
            if key in motion
        ):
            raise RuntimeError("unexpected_enabled_control_plugin")
        server.local_plugins.set_enabled("worldstate", True)
        server.controller.start()
        world = server.local_plugins.records["worldstate"].plugin
        deadline = time.monotonic() + args.seconds
        with args.output.open("x") as out:
            while time.monotonic() < deadline:
                snap = world.capture_observation()["snapshot"]
                if snap:
                    joints = {
                        k: {
                            field: v.get(field)
                            for field in (
                                "abi_status",
                                "abi_issues",
                                "position_raw",
                                "phase",
                                "feedback_valid",
                                "session_id",
                                "backend",
                                "control_enabled",
                                "feedback_seq",
                                "tolerance_raw",
                                "write_started_ns",
                                "write_finished_ns",
                                "goal_id",
                                "command_written",
                                "last_written_deg",
                                "motion_configured",
                            )
                        }
                        for k, v in snap["joints"].items()
                    }
                    print(
                        json.dumps(dict(sources=snap["sources"], joints=joints)),
                        file=out,
                        flush=True,
                    )
                time.sleep(0.25)
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
