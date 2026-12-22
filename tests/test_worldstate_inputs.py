"""Offline contracts for external sensor plugins. No hardware packages required."""
import threading
import time
from types import SimpleNamespace as NS

from astrbot_ex.worldstate.inputs import SubscriptionInputs
from astrbot_ex.worldstate.sources import RosReader


def test_readers_are_independent_and_late_reads_cannot_cross_reset():
    gate = threading.Event()
    entered = threading.Event()
    closed = threading.Event()
    calls = []

    def blocked():
        calls.append(1)
        entered.set()
        gate.wait(3)
        return "old"

    def ready():
        return {"resource_created": True, "state": "active"}

    inputs = SubscriptionInputs()
    inputs.add("slow", NS(status=ready, take_latest=blocked, close=closed.set))
    inputs.add("fast", NS(status=ready, take_latest=lambda: "ok", close=lambda: None))
    try:
        jobs = inputs.poll()
        assert entered.wait(1)
        deadline = time.monotonic() + 1
        while "fast" not in jobs and time.monotonic() < deadline:
            jobs.update(inputs.poll())
        assert jobs["fast"].result()[1] == "ok"
        inputs.reset()
        for _ in range(5):
            assert "slow" not in inputs.poll()
        assert len(calls) == 1
        inputs.handles["slow"].take_latest = lambda: "new"
        gate.set()
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            job = inputs.poll().get("slow")
            if job:
                assert job.result()[1] == "new"
                break
        else:
            raise AssertionError("no sample after recovery")
    finally:
        gate.set()
        inputs.close()
    assert closed.wait(1)


def test_declared_epoch_survives_empty_poll_and_restarts_frame_counter():
    class Message:
        def __init__(self, boot):
            self.boot = boot
            self.header = NS(stamp=NS(sec=1, nanosec=5))

        def get_fields_and_field_types(self):
            return {"boot": "string"}

    def item(boot):
        return NS(message=Message(boot), source_id="camera", received_monotonic_ns=time.monotonic_ns())

    status = dict(resource_created=True, state="active", owner_generation=1,
                  environment_generation=1, binding_generation=1)
    samples = iter([item("A"), None, item("A"), item("B")])
    mirror = NS(read=lambda: (next(samples), status), close=lambda: None)
    reader = RosReader(NS(subscription_mirror=lambda *_: mirror), "demo/msg/Frame", "/frames")
    first, sample = reader.read("boot")
    assert sample and first[-1] == "A"
    assert reader.read("boot") == (first, None)
    assert reader.read("boot") == (first, None)
    epoch, sample = reader.read("boot")
    assert sample and epoch[-1] == "B"
