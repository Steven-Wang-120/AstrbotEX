"""Read-only workstation trajectory calculation over a per-session SSH Unix socket."""

from collections import OrderedDict
from contextlib import contextmanager
import json
import socket
import socketserver
from tempfile import TemporaryDirectory
from pathlib import Path
import threading

import numpy as np

from . import active_cameras, digest
from .planner import Planner, array


def packet(value):
    return json.dumps(value, allow_nan=False, separators=(",", ":")).encode() + b"\n"


def receive(stream):
    data = stream.readline(16385)
    if len(data) > 16384 or not data.endswith(b"\n"):
        raise ValueError("invalid_plan_packet")
    return json.loads(data)


class StationPlans:
    def __init__(self, profile):
        self.hash = digest(profile)
        self.p = profile
        self.frames = OrderedDict()
        self.lock = threading.Lock()
        self.planner = (
            Planner(profile) if profile.get("mode") == "commissioned" else None
        )

    def remember(self, row):
        if not row.get("validated_exposure") or not row.get("driver"):
            return
        key = digest(row["identity"])
        with self.lock:
            self.frames[key] = (
                tuple(row["raw"]),
                row["driver"],
                row["identity"]["camera_id"],
            )
            if len(self.frames) > 32:
                self.frames.popitem(last=False)

    def calculate(self, request):
        if not self.planner or request["profile_hash"] != self.hash:
            raise ValueError("workstation_profile_unavailable")
        raw = array(request["raw"], (3,))
        goal = array(request["xyz"], (3,))
        with self.lock:
            sources = [self.frames.get(digest(ident)) for ident in request["frames"]]
        if (
            len(sources) != len(active_cameras(self.p))
            or not all(sources)
            or tuple(r[2] for r in sources) != active_cameras(self.p)
        ):
            raise ValueError("workstation_frames_unavailable")
        if any(r[1] != sources[0][1] for r in sources) or any(
            np.max(np.abs(raw - r[0])) > self.p["settle_raw"] for r in sources
        ):
            raise ValueError("workstation_pose_changed")
        return dict(request_hash=digest(request), route=self.planner.route(raw, goal))


@contextmanager
def serve(plans):
    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            self.request.settimeout(1)
            try:
                reply = plans.calculate(receive(self.rfile))
            except (ValueError, KeyError, TypeError, OSError) as exc:
                reply = {"error": str(exc)}
            self.wfile.write(packet(reply))

    with TemporaryDirectory(prefix="fw-plan-") as temporary:
        path = str(Path(temporary) / "plan.sock")
        with socketserver.UnixStreamServer(path, Handler) as server:
            thread = threading.Thread(
                target=server.serve_forever,
                kwargs=dict(poll_interval=0.05),
                daemon=True,
            )
            thread.start()
            try:
                yield path
            finally:
                server.shutdown()
                thread.join()


def checked_route(planner, raw, xyz, base, wrist):
    if planner.p.get("planner_host") == "onboard":
        return planner.route(raw, xyz)
    path = base.get("planner_socket")
    if not path or (wrist is not None and path != wrist.get("planner_socket")):
        raise ValueError("workstation_planner_unavailable")
    request = dict(
        profile_hash=base["profile_hash"],
        raw=list(raw),
        xyz=list(xyz),
        frames=[r["identity"] for r in (base, wrist) if r is not None],
    )
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(0.2)
        sock.connect(path)
        sock.sendall(packet(request))
        with sock.makefile("rb") as stream:
            reply = receive(stream)
    if reply.get("error"):
        raise ValueError(reply["error"])
    local = planner.route(raw, xyz)
    if reply.get("request_hash") != digest(request) or reply.get("route") != [
        list(x) for x in local
    ]:
        raise ValueError("workstation_route_mismatch")
    return local
