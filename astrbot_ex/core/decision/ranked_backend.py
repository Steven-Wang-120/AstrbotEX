"""Route inference only. Never retry an action dispatch or a canceled request."""
import threading
from contextlib import contextmanager
from urllib.parse import urlsplit

from .backends.openai_json import BindingError


class EndpointSlots:
    """Share admission between runtime clients, aliases, and diagnostic probes."""
    def __init__(self):
        self._lock = threading.Lock()
        self._active = set()
        self._draining = {}

    @staticmethod
    def key(member):
        url = getattr(getattr(member, "config", None), "base_url", "")
        if not url:
            return id(member)
        p = urlsplit(url)
        host = p.hostname or ""
        if host in {"localhost", "::1"}:
            host = "127.0.0.1"
        return (p.scheme, host.rstrip("."), p.port or (443 if p.scheme == "https" else 80))

    @staticmethod
    def busy(member):
        return bool(getattr(getattr(member, "inner", member), "transport_busy", False))

    @contextmanager
    def acquire(self, member):
        key = self.key(member)
        with self._lock:
            self._draining = {k: v for k, v in self._draining.items() if self.busy(v)}
            if key in self._active or key in self._draining or self.busy(member):
                raise BindingError("source_busy")
            self._active.add(key)
        try:
            yield
        finally:
            with self._lock:
                self._active.discard(key)
                if self.busy(member):
                    self._draining[key] = member


class RankedBackend:
    def __init__(self, members, slots=None):
        self.members = members
        self.slots = slots or EndpointSlots()
        self._last = 0
        self._attempt = None
        self._generation = 0
        self._closed = False
        self._guard = threading.RLock()
        self._slot = threading.Lock()

    @property
    def generation(self):
        return next((m.generation for _, m in self.members if hasattr(m, "generation")), None)

    def routing_status(self):
        with self._guard:
            return dict(self._attempt) if self._attempt else None

    def _check(self, epoch):
        if self._closed or epoch != self._generation:
            raise BindingError("canceled")

    def _call(self, method, *args, **kwargs):
        with self._guard:
            epoch = self._generation
        if not self._slot.acquire(blocking=False):
            raise BindingError("busy")
        last_error = None
        skip = set()
        try:
            for i, (row, member) in enumerate(self.members):
                fn = getattr(member, method, None)
                endpoint = self.slots.key(member)
                if not callable(fn) or endpoint in skip:
                    continue
                for n in range(1, 4):
                    try:
                        with self.slots.acquire(member):
                            with self._guard:
                                self._check(epoch)
                                self._last = i
                                self._attempt = dict(row, rank=i + 1, attempt=n)
                            result = fn(*args, **kwargs)
                    except Exception as exc:
                        code = getattr(exc, "code", "")
                        with self._guard:
                            self._check(epoch)
                        if code == "source_busy" or code == "busy" and self.slots.busy(member):
                            if last_error is None:
                                last_error = exc
                            skip.add(endpoint)
                            break
                        if code != "deadline_exceeded" and not isinstance(exc, TimeoutError):
                            raise
                        last_error = exc
                        if self.slots.busy(member):
                            skip.add(endpoint)
                            break
                        continue
                    with self._guard:
                        self._check(epoch)
                        return result
            if last_error is not None:
                raise last_error
            raise BindingError("no_compatible_model")
        finally:
            self._slot.release()

    def __getattr__(self, name):
        if name in {"decide", "bind_actions", "request_step_json", "consume_instruction", "bind_primitive"}:
            if any(callable(getattr(m, name, None)) for _, m in self.members):
                return lambda *a, **kw: self._call(name, *a, **kw)
            raise AttributeError(name)
        if name in {"config", "last_record", "execution_capability", "last_instruction_record",
                    "min_confidence", "execution_allowed", "primitive_only", "text_action_only",
                    "supports_instruction_input", "epoch"}:
            return getattr(self.members[self._last][1], name)
        raise AttributeError(name)

    def status(self):
        return getattr(self.members[self._last][1], "status", lambda: {})()

    def cancel(self):
        with self._guard:
            self._generation += 1
            for _, member in self.members:
                cancel = getattr(member, "cancel", None)
                if cancel:
                    cancel()

    def close(self):
        with self._guard:
            self._closed = True
            self._generation += 1
            for _, member in self.members:
                member.close()
