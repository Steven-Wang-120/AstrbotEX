from types import SimpleNamespace as NS
from threading import RLock

import pytest

from astrbot_ex.jetmax_permissions import JointPermissions, PATH
from tests.test_dashboard_auth import SETUP, request, running


def test_permissions_require_auth_and_static_script(tmp_path):
    with running(str(tmp_path)) as url:
        assert request(url, PATH)[0] == 401
        cookie = request(url, "/api/auth/setup", SETUP)[2]["Set-Cookie"].split(";")[0]
        assert request(url, "/dashboard/joint-access.js", cookie=cookie)[0] == 200
        code, state, _ = request(url, PATH, cookie=cookie)
        assert code == 200 and not state["installed"]
        assert len(state["joints"]) == 4 and all(not j["allowed"] for j in state["joints"].values())
        change = dict(joint="gripper", revision=state["revision"], allowed=True)
        assert request(url, PATH, change, cookie)[0] == 409
        assert request(url, PATH, dict(change, allowed=False), cookie)[0] == 200
        assert request(url, PATH, dict(change, allowed=False), cookie)[0] == 409


def test_permission_is_per_axis_and_revocation_works_offline():
    calls = []
    dispatcher = NS(_lock=RLock(), cancel=lambda *args: calls.append(args))
    def revoke(key):
        dispatcher.locked_resources |= {key}
        return [("command", "binding")]
    dispatcher.lock_resource = revoke
    permissions = JointPermissions(dispatcher)
    plugin = NS(joint_availability=lambda: {"gripper": {"reason": ""}, "arm_base": {"reason":"stale"}})
    slot = NS(enabled=True, runtime_started=True, plugin=plugin)
    server = NS(controller=NS(runtime=NS(registry={"jetmax_joint": slot})),
                local_plugins=NS(records={"jetmax_joint": slot}))
    def change(joint, value):
        return permissions.change(server, dict(joint=joint, allowed=value, revision=permissions.revision))
    with pytest.raises(ValueError, match="stale"):
        change("arm_base", True)
    assert change("gripper", True)["joints"]["gripper"]["allowed"]
    assert len(dispatcher.locked_resources) == 3 and not calls
    slot.runtime_started = False
    assert not change("gripper", False)["joints"]["gripper"]["allowed"]
    assert calls == [("command","binding","joint_permission_revoked")]
