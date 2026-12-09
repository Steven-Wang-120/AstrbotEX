"""The previous mode is an operating preference, never proof that motion stopped."""
import json

from .config import ManagementError, atomic_json, storage_recovery_pending


class PendingBackend:
    execution_allowed = False

    def decide(self, snapshot):
        raise RuntimeError("saved_backend_not_loaded")

    def status(self):
        return {"error_code": "saved_backend_not_loaded"}

    def close(self):
        pass


class SessionMode:
    def __init__(self, root):
        self.path = root / "execution" / "decision_mode.json"

    def read(self):
        path = self.path
        if path.is_symlink() or storage_recovery_pending(path):
            raise ManagementError("mode_checkpoint_unavailable")
        if not path.exists():
            return "disabled"
        try:
            if not path.is_file() or path.stat().st_size > 1024:
                raise ValueError()
            value = json.loads(path.read_text(encoding="utf8"))
            if (not isinstance(value, dict) or set(value) != {"schema_version", "mode"}
                    or type(value["schema_version"]) is not int or value["schema_version"] != 1
                    or value["mode"] not in ("disabled", "shadow", "execute")):
                raise ValueError()
            return value["mode"]
        except (OSError, ValueError, TypeError) as exc:
            raise ManagementError("mode_checkpoint_unavailable") from exc

    def write(self, mode):
        atomic_json(self.path, {"schema_version": 1, "mode": mode})
