"""Bounded latest-value work for independent, potentially slow I/O endpoints."""
from collections import OrderedDict
from concurrent.futures import Future
import threading


class LatestWorker:
    """One in-flight job, one replacement per key. Never join a foreign callback."""

    def __init__(self, name, capacity=1, *, idle_timeout=1):
        self.name = name
        self.idle_timeout = idle_timeout
        self.closed = False
        self.capacity = capacity
        self.cv = threading.Condition()
        self.pending = OrderedDict()
        self.running = False

    def submit(self, key, fn, *args):
        future = Future()
        with self.cv:
            if self.closed:
                raise RuntimeError("worker_closed")
            old = self.pending.pop(key, None)
            if old is None and len(self.pending) >= self.capacity:
                _, old = self.pending.popitem(last=False)
            if old:
                old[0].cancel()
            self.pending[key] = future, fn, args
            if not self.running:
                threading.Thread(target=self._run, name=self.name, daemon=True).start()
                self.running = True
            self.cv.notify()
        return future

    def cancel_pending(self):
        with self.cv:
            for future, _, _ in self.pending.values():
                future.cancel()
            self.pending.clear()
            self.cv.notify()

    def close(self):
        """Drain queued cleanup on the worker thread without waiting for foreign I/O."""
        with self.cv:
            self.closed = True
            self.cv.notify()

    def _run(self):
        while True:
            with self.cv:
                self.cv.wait_for(lambda: self.pending or self.closed, self.idle_timeout)
                if not self.pending:
                    self.running = False
                    return
                _, (future, fn, args) = self.pending.popitem(last=False)
            if future.set_running_or_notify_cancel():
                try:
                    future.set_result(fn(*args))
                except BaseException as exc:
                    future.set_exception(exc)
            del future, fn, args
