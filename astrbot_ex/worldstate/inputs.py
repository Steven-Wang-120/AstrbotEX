"""Shared nonblocking reads for plugins with independent subscription handles."""
from concurrent.futures import wait

from astrbot_ex.core.latest import LatestWorker


class SubscriptionInputs:
    """The owning actor calls poll, reset and close. Only workers touch I/O."""

    def __init__(self):
        self.handles = {}
        self._lanes = {}
        self._jobs = {}
        self._generation = 0

    def add(self, port, handle):
        if port in self.handles:
            raise ValueError("duplicate_subscription")
        self.handles[port] = handle
        self._lanes[port] = LatestWorker("sensor-" + port)

    def reset(self):
        # Never enqueue a second read behind an in-flight read. Discard its
        # result if the runtime or binding changed while it was blocked.
        self._generation += 1

    @staticmethod
    def _read(handle):
        status = handle.status()
        if not status.get("resource_created") or status.get("state") in ("error", "closed", "disabled"):
            return status, None
        return status, handle.take_latest()

    def poll(self):
        started = []
        for port, handle in self.handles.items():
            if port not in self._jobs:
                job = self._lanes[port].submit("read", self._read, handle)
                self._jobs[port] = self._generation, job
                started.append(job)
        if started:
            wait(started, timeout=.005)
        ready = {}
        for port, (generation, job) in list(self._jobs.items()):
            if job.done():
                del self._jobs[port]
                if generation == self._generation:
                    ready[port] = job
        return ready

    def close(self):
        closing = []
        for port, handle in self.handles.items():
            lane = self._lanes[port]
            closing.append(lane.submit("close", handle.close))
            lane.close()
        if closing:
            wait(closing, timeout=.05)
        self._jobs.clear()
        self._lanes.clear()
        self.handles.clear()
