"""Management and trusted upper-control projections of the same live views."""

from astrbot_ex.core.decision.config import ManagementError
from .service import ViewConflict
from .sources import declared_ros_fields
from .projection import source_parts

CONTROL_METHOD = "upper.worldstate.read"
CHUNK = 128 * 1024


def management(handler, method):
    prefix = "/api/v1/ex/worldstate/"
    path = handler._path()
    if not path.startswith(prefix):
        return False
    action = path[len(prefix):]
    service = handler.server.worldstate
    try:
        if method == "GET" and action == "catalog":
            data = dict(sources=service.catalog(), consumers=service.plugins.installed_ids())
        elif method == "GET" and action == "views":
            data = service.config()
        elif method == "POST":
            body = handler._read_json()
            if action == "save":
                data = service.change(body.get("revision"), view=body.get("view"))
            elif action == "delete":
                data = service.change(body.get("revision"), delete=body["id"])
            elif action == "preview":
                data = service.read(body["id"])
            elif action == "fields":
                kind, typ, _ = source_parts(body["key"])
                data = dict(fields=declared_ros_fields(typ)) if kind == "ros" else {"fields": []}
            else:
                raise KeyError(action)
        else:
            raise KeyError(action)
        handler._send_json(dict(ok=True, **data))
    except ViewConflict as exc:
        handler._send_json(dict(ok=False, error=str(exc)), 409)
    except ManagementError as exc:
        handler._send_json(dict(ok=False, error=exc.code), exc.status)
    except (KeyError, TypeError, ValueError, ImportError, AttributeError) as exc:
        handler._send_json(dict(ok=False, error=str(exc)), 400)
    return True


def upper_read(service, trusted, body, binary):
    if (binary is not None or not trusted or not trusted.ready or not isinstance(body, dict)
            or body.get("ex_session") != trusted.ex_session or body.get("robot_id") != trusted.robot_id
            or body.get("route_ref") not in trusted.route_refs or
            not isinstance(body.get("conversation"), str) or not 1 <= len(body["conversation"]) <= 256):
        return {"ok": False, "error": "session_mismatch"}, None
    identity = {k: body[k] for k in ("ex_session", "robot_id", "route_ref", "conversation")}
    try:
        op = body.get("op")
        chunk = None
        if op == "list":
            result = {"views": service.assigned("astrbot")}
        elif op == "read":
            result = service.read(body["view_id"], "astrbot", body.get("fields"))
        elif op == "image":
            image = service.image(body["view_id"], "astrbot", body["ref"])
            offset = body.get("offset", 0)
            if type(offset) is not int or not 0 <= offset < len(image):
                raise ValueError("invalid_offset")
            chunk = image[offset:offset + CHUNK]
            result = dict(ref=body["ref"], offset=offset, size=len(image))
        else:
            raise ValueError("invalid_read_operation")
        return dict(ok=True, **identity, result=result), chunk
    except (KeyError, TypeError, ValueError) as exc:
        return dict(ok=False, **identity, error=str(exc)), None
