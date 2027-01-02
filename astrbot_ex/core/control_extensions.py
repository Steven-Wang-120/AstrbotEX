"""Optional Control namespaces owned by enabled action plugins."""
import re
from threading import RLock


class ControlExtensions:
    def __init__(self, server, data_root):
        self.server = server
        self.data_root = data_root
        self._lock = RLock()
        self._routes = {}
        self._closed = False

    def attach(self, plugin, namespace, factory):
        if (not re.fullmatch(r"[a-z][a-z0-9_]{0,47}", namespace)
                or namespace in {"upper", "decision", "interaction", "system", "bridge", "runtime"}):
            raise ValueError("reserved_control_namespace")
        with self._lock:
            if self._closed or namespace in self._routes:
                raise ValueError("control_namespace_unavailable")
            extension = factory(self.server, self.data_root)
            self._routes[namespace] = (plugin, extension)
        return extension

    def detach(self, plugin, namespace):
        with self._lock:
            entry = self._routes.get(namespace)
            if not entry or entry[0] is not plugin:
                return
            del self._routes[namespace]
        entry[1].close()

    def get(self, namespace):
        with self._lock:
            entry = self._routes.get(namespace)
        if entry:
            slot = self.server.controller.runtime.registry.get(entry[0].id)
            if slot and slot.enabled and slot.state == "ready" and slot.plugin is entry[0]:
                return entry[1]
        return None

    def require(self, namespace):
        extension = self.get(namespace)
        if extension is None:
            raise ValueError("control_extension_unavailable")
        return extension

    def management(self, handler, method):
        # The caller has already checked authentication and the management origin.
        path = handler._path()
        prefix = "/api/v1/ex/extensions/"
        if not path.startswith(prefix):
            return False
        extension = self.get(path[len(prefix):].split("/", 1)[0])
        manage = getattr(extension, "management", None)
        return bool(manage and manage(handler, method))

    def close(self):
        with self._lock:
            self._closed = True
            entries = list(self._routes.values())
            self._routes.clear()
        errors = []
        for _, extension in entries:
            try:
                extension.close()
            except Exception as exc:
                errors.append(exc)
        if errors:
            raise RuntimeError("control extension shutdown failed") from errors[0]
