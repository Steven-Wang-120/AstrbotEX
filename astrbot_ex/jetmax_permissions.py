"""Session-only EX resource locks. A switch never sends a motion command."""
import uuid

JOINTS = ("arm_base", "arm_shoulder", "arm_elbow", "gripper")
RESOURCES = frozenset("jetmax." + name for name in JOINTS)
PATH = "/api/v1/ex/jetmax/joints"


class JointPermissions:
    def __init__(self, dispatcher):
        self.dispatcher = dispatcher
        self.revision = uuid.uuid4().hex
        dispatcher.locked_resources = RESOURCES

    def snapshot(self, server):
        slot = server.controller.runtime.registry.get("jetmax_joint")
        plugin = slot.plugin if slot and slot.enabled and slot.runtime_started else None
        rows = {}
        if plugin and hasattr(plugin, "joint_availability"):
            rows = plugin.joint_availability()
        with self.dispatcher._lock:
            return dict(ok=True, revision=self.revision,
                        installed="jetmax_joint" in server.local_plugins.records,
                        joints={name: dict(rows.get(name, {"reason": "plugin_inactive"}),
                                           allowed="jetmax." + name not in self.dispatcher.locked_resources)
                                for name in JOINTS})

    def change(self, server, body):
        if (not isinstance(body, dict) or set(body) != {"joint", "allowed", "revision"}
                or body["joint"] not in JOINTS or type(body["allowed"]) is not bool):
            raise ValueError("invalid_joint_setting")
        name = body["joint"]
        resource = "jetmax." + name
        if body["allowed"]:
            row = self.snapshot(server)["joints"][name]
            if row.get("reason"):
                raise ValueError(row["reason"])
        with self.dispatcher._lock:
            if body["revision"] != self.revision:
                raise ValueError("joint_revision_conflict")
            if body["allowed"]:
                self.dispatcher.locked_resources -= {resource}
                affected = []
            else:
                affected = self.dispatcher.lock_resource(resource)
            self.revision = uuid.uuid4().hex
        for command_id, binding in affected:
            try:
                self.dispatcher.cancel(command_id, binding, "joint_permission_revoked")
            except KeyError:
                continue  # The parent finished before cancellation.
        return self.snapshot(server)


def management(handler, method):
    if handler._path() == "/api/v1/ex/jetmax/machine":
        try:
            body = handler._read_json() if method == "POST" else None
            if method == "POST" and not isinstance(body, dict):
                raise ValueError("invalid_machine_settings")
            slot = handler.server.controller.runtime.registry.get("jetmax_basic_actions")
            if slot and slot.has_method("machine_settings"):
                result = slot.plugin.machine_settings(handler.server, body)
            else:
                result = dict(ok=True, installed=False)
            handler._send_json(result)
        except (ValueError, KeyError, OSError, TypeError) as exc:
            handler._send_json(dict(ok=False, error=str(exc)), 409)
        return True
    if handler._path() != PATH:
        return False
    server = handler.server
    permissions = server.joint_permissions
    try:
        if method == "GET":
            result = permissions.snapshot(server)
        else:
            result = permissions.change(server, handler._read_json())
        handler._send_json(result)
    except (ValueError, RuntimeError, KeyError) as exc:
        handler._send_json(dict(ok=False, error=str(exc)), 409)
    return True
