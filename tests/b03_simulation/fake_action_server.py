"""B03-03 simulated control endpoint: a scriptable, deterministic fake ActionServer.

This module is the *test-side* stand-in for the native ROS 2 action client that
``astrbot_ex.core.environments.plugin_api._CommandPort`` calls through.  It is
deliberately independent:

* **standard library only** -- importing it never imports ROS, rclpy, rosidl or any
  product module, so it runs in a bare CPython (the project venv has no rclpy) and can
  be promoted into ``repo/tests`` unchanged;
* **no sleeping to guess ordering** -- every wait is a ``threading.Condition`` wait for
  a caller-supplied predicate with a hard deadline.  A deadline breach raises
  :class:`BarrierTimeout` (an ``AssertionError``) instead of continuing;
* **scriptable** -- each goal carries a script that decides what the server does:
  accept, reject, delay the acknowledgement by N deterministic advance points, drop
  feedback, drop the result, fail the cancel, drop the connection, or return a result
  only after the local side already declared the outcome unknown;
* **fact-recording** -- every send / acknowledgement / feedback / result / cancel is
  kept as an immutable fact carrying the goal uuid in hex, a deep copy of the request,
  a call index and the identity of the thread that performed it.  Those facts are what
  the tests assert on for "same goal identity, no new motion, unknown resource not
  released".

Verified seam (read-only, product copy ``.../03_simulation/repo``, 2026-11-30;
line numbers are from that copy):

``astrbot_ex/core/environments/plugin_api.py``
    * ``_CommandPort.flush_one`` :728-859 -- calls ``native.server_is_ready()`` (:776)
      and then ``native.send_goal_async(payload, goal_uuid=..., feedback_callback=...)``
      inside ``_send`` (:806-815; the legacy lane is :842-849).
    * ``_goal_done`` :861-879 -- ``handle = future.result()``;
      ``bytes(handle.goal_id.uuid).hex() != op.goal_id`` -> ``unknown``;
      ``handle.accepted`` False -> ``rejected``; else ``handle.get_result_async()``.
    * ``_receive_feedback`` :880-891 -- reads ``packet.feedback``.
    * ``_result_done`` :892-904 -- ``response.status`` in ``{4, 5, 6}`` plus
      ``response.result``.
    * ``_cancel_done`` :905-917 -- ``response.return_code == 0`` **and**
      ``any(bytes(item.goal_id.uuid).hex() == op.goal_id for item in
      response.goals_canceling)``.
    * ``RosCommandOperation.snapshot`` :495-505 -- the polling surface tests assert on.
``astrbot_ex/core/environments/ros2/adapter.py``
    * ``attach`` :176-234 -- builds ``rclpy.action.ActionClient(node, cls, topic, ...)``
      and stores it as ``port.native``; ``detach`` :236-258 calls ``native.destroy()``.
``tests/test_ros2_command_clients.py``
    * ``NativeAction.send_goal_async(self, request, *, goal_uuid, feedback_callback)``
      :57-61 -- exactly the two keyword arguments this fake mirrors.
    * ``NativeGoal`` :34-47 -- ``accepted``, ``goal_id``, ``get_result_async()``,
      ``cancel_goal_async()``; ``NativeAction.sent`` :55-62 -- the recorded sends.

The fake is *not* a ROS node, does not touch the network, and never claims physical
motion or a physical stop.  ``status == 4`` here means "the simulated server said
succeeded"; it is protocol evidence only.
"""
from __future__ import annotations

import copy
import dataclasses
import json
import os
import threading
import time
import uuid
from collections import deque
from concurrent.futures import Future
from types import SimpleNamespace

__all__ = [
    "SCHEMA",
    "Scenario",
    "SCENARIOS",
    "make_script",
    "Script",
    "CrashWindow",
    "CRASH_WINDOWS",
    "CrashMode",
    "FakeServerError",
    "ScriptError",
    "FakeTransportError",
    "BarrierTimeout",
    "DeterministicBarrier",
    "NOTIFIER",
    "wait_until",
    "CrashInjector",
    "FactLog",
    "SendFact",
    "AckFact",
    "FeedbackFact",
    "ResultFact",
    "CancelFact",
    "ServiceCallFact",
    "DestroyFact",
    "WireFact",
    "GoalSession",
    "FakeGoalHandle",
    "FakeUUID",
    "ActionResult",
    "CancelResponse",
    "FeedbackPacket",
    "FakeGoalInfo",
    "FakeActionServer",
    "FakeActionClient",
    "FakeServiceServer",
    "FakeServiceClient",
    "FakeCommandAdapter",
    "goal_uuid_hex",
    "describe_payload",
    "default_action_type",
    "default_service_type",
    "read_crash_marker",
    "workspace_tmpdir",
]

#: Bumped when a fact/session field changes shape; tests may pin it.
SCHEMA = "b03.fake-action-server.v1"


# --------------------------------------------------------------------------- #
# Scenario catalogue
# --------------------------------------------------------------------------- #
class Scenario(str):
    """Scriptable behaviours, one per fault the acceptance matrix requires.

    A ``str`` subclass so a scenario can be written as a plain string anywhere.
    """

    ACCEPT = "accept"
    REJECT = "reject"
    DELAYED_ACCEPT = "delayed_accept"
    DROP_FEEDBACK = "drop_feedback"
    DROP_RESULT = "drop_result"
    CANCEL_FAIL = "cancel_fail"
    DISCONNECT = "disconnect"
    LATE_RESULT_AFTER_UNKNOWN = "late_result_after_unknown"
    # Extensions used by the identity / no-new-motion invariants:
    MISMATCH_ACK = "mismatch_ack"
    SEND_FAILURE = "send_failure"


SCENARIOS = (
    Scenario.ACCEPT,
    Scenario.REJECT,
    Scenario.DELAYED_ACCEPT,
    Scenario.DROP_FEEDBACK,
    Scenario.DROP_RESULT,
    Scenario.CANCEL_FAIL,
    Scenario.DISCONNECT,
    Scenario.LATE_RESULT_AFTER_UNKNOWN,
    Scenario.MISMATCH_ACK,
    Scenario.SEND_FAILURE,
)


# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #
class FakeServerError(RuntimeError):
    """Base class for misuse of this simulator."""


class ScriptError(FakeServerError):
    """A scripted action does not fit the current session state (e.g. ack twice)."""


class FakeTransportError(FakeServerError):
    """Raised from ``send_goal_async`` by the ``send_failure`` script.

    The send fact is recorded *before* the raise, so the caller can prove that the
    native call was entered; whether the goal reached the server is unknowable.
    """


class BarrierTimeout(AssertionError):
    """A bounded deterministic wait expired.

    Subclasses ``AssertionError`` on purpose: a timeout must fail the test, never let
    it continue with a guessed ordering.
    """


# --------------------------------------------------------------------------- #
# Deterministic barrier: the only way this module waits
# --------------------------------------------------------------------------- #
class DeterministicBarrier:
    """A generation-counted condition variable with a deadline.

    ``wait_until`` evaluates the predicate **outside** the condition lock and only
    blocks on generation changes.  That matters: the product's native callbacks run
    while holding ``port.lock``, so a waiter that evaluated its predicate while holding
    this condition would invert the order (``port.lock -> condition`` from the notifier
    against ``condition -> port.lock`` from the waiter) and could deadlock.
    """

    def __init__(self, name="default"):
        self.name = name
        self._cond = threading.Condition()
        self._generation = 0
        self._waiters = 0

    @property
    def generation(self):
        with self._cond:
            return self._generation

    @property
    def waiters(self):
        with self._cond:
            return self._waiters

    def notify(self):
        """Wake every waiter.  Safe to call while the caller holds its own locks."""
        with self._cond:
            self._generation += 1
            self._cond.notify_all()

    def wait_until(self, predicate, timeout=5.0, *, message=""):
        """Return True once ``predicate()`` is truthy; raise ``BarrierTimeout`` on expiry."""
        if not callable(predicate):
            raise TypeError("predicate must be callable")
        timeout = float(timeout)
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        deadline = time.monotonic() + timeout
        label = message or getattr(predicate, "__name__", "predicate")
        while True:
            if predicate():
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise BarrierTimeout(
                    f"{self.name}: timed out after {timeout:.3f}s waiting for {label!r}")
            with self._cond:
                generation = self._generation
                if self._generation == generation:
                    self._waiters += 1
                    try:
                        self._cond.wait(remaining)
                    finally:
                        self._waiters -= 1


#: Process-wide barrier that every fake server and injector also notifies, so a test
#: may use the module-level ``wait_until`` without threading a barrier reference through.
NOTIFIER = DeterministicBarrier("b03-fake-action-server")


def wait_until(predicate, timeout=5.0, *, message="", barrier=None):
    """Module-level convenience: :meth:`DeterministicBarrier.wait_until`."""
    return (barrier or NOTIFIER).wait_until(predicate, timeout, message=message)


# --------------------------------------------------------------------------- #
# Crash injection: four named windows, two modes
# --------------------------------------------------------------------------- #
class CrashWindow(str):
    """Named crash windows (``str`` subclass so scripts and logs read naturally)."""

    INTENT_PERSISTED_NOT_SENT = "intent_persisted_not_sent"
    SEND_UNCERTAIN = "send_uncertain"
    SERVER_ACCEPTED_LOCAL_UNSAVED = "server_accepted_local_unsaved"
    RESULT_RETURNED_LOCAL_UNSAVED = "result_returned_local_unsaved"


CRASH_WINDOWS = (
    CrashWindow.INTENT_PERSISTED_NOT_SENT,
    CrashWindow.SEND_UNCERTAIN,
    CrashWindow.SERVER_ACCEPTED_LOCAL_UNSAVED,
    CrashWindow.RESULT_RETURNED_LOCAL_UNSAVED,
)


class CrashMode(str):
    BLOCK = "block"   # park the flow at the window, let the test inspect, then release
    EXIT = "exit"     # write a crash marker, then os._exit (real crash semantics)


def _write_marker(path, payload):
    """Append one JSON line and force it to disk before the process dies."""
    line = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=repr) + "\n"
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(line)
        handle.flush()
        try:
            os.fsync(handle.fileno())
        except OSError:
            pass  # the bytes are already handed to the OS; fsync is best effort


def read_crash_marker(path):
    """Read back the JSON lines written by an ``exit``-mode checkpoint."""
    rows = []
    try:
        with open(path, "r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if line:
                    rows.append(json.loads(line))
    except FileNotFoundError:
        return []
    return rows


class CrashInjector:
    """The four crash windows with explicit trigger / release / recover interfaces.

    Where each window sits in the real call chain:

    ``intent_persisted_not_sent``
        The segment intent store returned ``created`` and ``submit_controlled``
        returned its ``ControlledGoalRef``, but ``flush_one`` was never called.  The
        fake server is not involved: the test driver calls :meth:`checkpoint` itself.
    ``send_uncertain``
        ``_CommandPort._send`` already stamped ``state='submitted'`` /
        ``_submitted_at`` and entered ``native.send_goal_async``.  Whether the goal
        reached the server is unknowable.  Fired by :class:`FakeActionServer` at the
        first instruction of the send handler -- the send fact is recorded first, so a
        blocked test can already see "the native call was entered".
    ``server_accepted_local_unsaved``
        The simulated server has accepted the goal, but the local acknowledgement
        future has not been resolved, so the product's ``_goal_done`` never ran.
        Fired inside :meth:`FakeActionServer._resolve_ack` after the session is marked
        accepted and before ``ack_future.set_result``.
    ``result_returned_local_unsaved``
        The simulated server produced the terminal result, but the local
        ``_result_done`` has not consumed it.  Fired inside
        :meth:`FakeActionServer.resolve_result` after the server state is final and
        before ``result_future.set_result``.

    Trigger: :meth:`arm` (or :meth:`arm_all`).  Recover: :meth:`release` (block mode)
    or :meth:`reset` (forget hits / clear windows after a restart).
    """

    def __init__(self, *, barrier=None, exit_code=0, marker_path=None):
        self.barrier = barrier or NOTIFIER
        self.default_exit_code = int(exit_code)
        self.default_marker_path = marker_path
        self._lock = threading.RLock()
        self._armed = {}
        self._reached = {window: threading.Event() for window in CRASH_WINDOWS}
        self._released = {window: threading.Event() for window in CRASH_WINDOWS}
        self._hits = []
        self._seq = 0

    # -- arming ------------------------------------------------------------
    def arm(self, window, *, mode=CrashMode.BLOCK, exit_code=None,
            marker_path=None, note=""):
        """Arm one window.  Re-arming resets its reached/released flags."""
        window = str(window)
        if window not in CRASH_WINDOWS:
            raise ScriptError(f"unknown crash window: {window!r}")
        if mode not in (CrashMode.BLOCK, CrashMode.EXIT):
            raise ScriptError(f"unknown crash mode: {mode!r}")
        if mode == CrashMode.EXIT and not (marker_path or self.default_marker_path):
            raise ScriptError("exit mode requires a marker_path")
        with self._lock:
            self._armed[window] = {
                "mode": mode,
                "exit_code": (self.default_exit_code if exit_code is None
                              else int(exit_code)),
                "marker_path": marker_path or self.default_marker_path,
                "note": note,
            }
            self._reached[window].clear()
            self._released[window].clear()
        self.barrier.notify()
        return self

    def arm_all(self, *, mode=CrashMode.BLOCK, note=""):
        for window in CRASH_WINDOWS:
            self.arm(window, mode=mode, note=note)
        return self

    def disarm(self, window=None):
        with self._lock:
            windows = list(self._armed) if window is None else [str(window)]
            for item in windows:
                self._armed.pop(item, None)
                self._released[item].set()
        self.barrier.notify()
        return self

    def is_armed(self, window):
        with self._lock:
            return str(window) in self._armed

    # -- firing ------------------------------------------------------------
    def checkpoint(self, window, **facts):
        """Fire one window if armed; no-op otherwise.

        Block mode blocks the calling thread until :meth:`release`; exit mode writes a
        marker line and calls ``os._exit``.  A block-mode checkpoint must not be called
        while holding a lock that the releasing thread needs (see README).
        """
        window = str(window)
        with self._lock:
            config = self._armed.get(window)
            if config is None:
                return None
            self._seq += 1
            hit = {
                "seq": self._seq,
                "window": window,
                "mode": config["mode"],
                "thread_ident": threading.get_ident(),
                "thread_name": threading.current_thread().name,
                "monotonic_ns": time.monotonic_ns(),
                "note": config["note"],
                "facts": {key: _plain(value) for key, value in facts.items()},
            }
            self._hits.append(hit)
            self._reached[window].set()
        self.barrier.notify()
        if config["mode"] == CrashMode.EXIT:
            _write_marker(config["marker_path"],
                          {"schema": SCHEMA, "event": "crash", "window": window, "hit": hit})
            os._exit(config["exit_code"])
        timeout = 10.0
        if not self._released[window].wait(timeout):
            raise BarrierTimeout(
                f"crash window {window!r} was not released within {timeout:.1f}s")
        return hit

    # -- observing / releasing --------------------------------------------
    def wait_reached(self, window, timeout=5.0):
        window = str(window)
        return self.barrier.wait_until(
            self._reached[window].is_set, timeout,
            message=f"crash window {window!r} to be reached")

    def reached(self, window):
        return self._reached[str(window)].is_set()

    def assert_not_reached(self, window, *, message=""):
        window = str(window)
        if self._reached[window].is_set():
            raise AssertionError(
                message or f"crash window {window!r} must not have been reached")

    def release(self, window=None):
        """Release (all) block-mode checkpoints."""
        with self._lock:
            windows = list(self._released) if window is None else [str(window)]
            for item in windows:
                self._released[item].set()
        self.barrier.notify()
        return self

    release_all = release

    def reset(self):
        """Forget hits and clear every window: the 'recovered' state for a new round."""
        with self._lock:
            self._armed.clear()
            self._hits.clear()
            self._seq = 0
            for window in CRASH_WINDOWS:
                self._reached[window].clear()
                self._released[window].clear()
        self.barrier.notify()
        return self

    # -- reading -----------------------------------------------------------
    @property
    def hits(self):
        with self._lock:
            return tuple(self._hits)

    def windows_hit(self):
        return tuple(sorted({hit["window"] for hit in self.hits}))

    def summary(self):
        return {
            "armed": sorted(self._armed),
            "reached": [window for window in CRASH_WINDOWS
                        if self._reached[window].is_set()],
            "hits": len(self.hits),
        }


# --------------------------------------------------------------------------- #
# Value objects the product actually touches
# --------------------------------------------------------------------------- #
class FakeUUID:
    """Stand-in for ``unique_identifier_msgs/msg/UUID``: ``.uuid`` is a byte list."""

    __slots__ = ("uuid",)

    def __init__(self, value):
        if isinstance(value, str):
            self.uuid = list(bytes.fromhex(value))
        else:
            self.uuid = list(bytes(value))

    @property
    def hex(self):
        return bytes(self.uuid).hex()

    def __eq__(self, other):
        if isinstance(other, FakeUUID):
            return self.uuid == other.uuid
        return NotImplemented

    def __hash__(self):
        return hash(bytes(self.uuid))

    def __repr__(self):
        return f"FakeUUID({self.hex})"


def goal_uuid_hex(value):
    """Resolve a goal uuid to lowercase hex from any of the shapes seen at this seam.

    Accepted: ``FakeUUID`` / real ``unique_identifier_msgs`` UUID (``.uuid`` bytes),
    a ``rrclpy`` ``GoalInfo`` (``.goal_id.uuid``), a :class:`FakeGoalHandle`
    (``.goal_id``), raw ``bytes``/``bytearray``, or a 32-character hex string.
    """
    if isinstance(value, str):
        text = value.strip().lower()
        if len(text) == 32:
            bytes.fromhex(text)  # validate
            return text
        raise ScriptError(f"not a 32-character goal uuid: {value!r}")
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).hex()
    inner = getattr(value, "uuid", None)
    if inner is not None:
        return bytes(inner).hex()
    nested = getattr(value, "goal_id", None)
    if nested is not None and nested is not value:
        return goal_uuid_hex(nested)
    raise ScriptError(f"object {type(value).__name__} exposes neither .uuid nor .goal_id")


@dataclasses.dataclass(frozen=True)
class Script:
    """What the server does with one goal, decided when the goal arrives."""

    scenario: str = "accept"
    frames: int = 0
    result_status: int = 4
    result: object = None
    return_code: int = 0
    goals_canceling: tuple = ()
    note: str = ""

    def describe(self):
        return {"scenario": str(self.scenario), "frames": self.frames,
                "result_status": self.result_status, "return_code": self.return_code,
                "goals_canceling": [str(item) for item in self.goals_canceling],
                "note": self.note}


def make_script(scenario=Scenario.ACCEPT, *, frames=None, note="", result_status=4,
                result=None, return_code=None, goals_canceling=None):
    """Build a :class:`Script` with scenario-appropriate defaults."""
    scenario = str(scenario)
    if scenario not in SCENARIOS:
        raise ScriptError(f"unknown scenario: {scenario!r}")
    if frames is None:
        frames = 3 if scenario == Scenario.DELAYED_ACCEPT else 0
    if return_code is None:
        return_code = 1 if scenario == Scenario.CANCEL_FAIL else 0
    return Script(scenario=scenario, frames=int(frames), result_status=int(result_status),
                  result=result, return_code=int(return_code),
                  goals_canceling=tuple(goals_canceling or ()), note=note)


@dataclasses.dataclass(frozen=True)
class ActionResult:
    """Shape of ``GetResult.Response``: only ``.status`` and ``.result`` are read."""

    status: int
    result: object = None


@dataclasses.dataclass(frozen=True)
class CancelResponse:
    """Shape of ``CancelGoal.Response``: ``.return_code`` and ``.goals_canceling``."""

    return_code: int
    goals_canceling: tuple = ()

    def __post_init__(self):
        object.__setattr__(self, "goals_canceling", tuple(self.goals_canceling))


@dataclasses.dataclass(frozen=True)
class FeedbackPacket:
    """Shape of a feedback message: only ``.feedback`` is read by the product."""

    feedback: object


@dataclasses.dataclass(frozen=True)
class FakeGoalInfo:
    """Shape of ``action_msgs/msg/GoalInfo`` inside ``CancelGoal.Response``.

    The product reads ``bytes(item.goal_id.uuid).hex()`` from each entry
    (``plugin_api.py:912``), so the entry must carry a nested ``.goal_id`` UUID.
    """

    goal_id: object
    stamp_ns: int = 0


class FakeGoalHandle:
    """The object the product receives from ``future.result()`` (rclpy ``ClientGoalHandle``).

    Only ``accepted``, ``goal_id``, ``get_result_async()`` and ``cancel_goal_async()``
    exist, because those are the only members ``_goal_done`` / ``flush_one`` touch.
    """

    __slots__ = ("_session",)

    def __init__(self, session):
        self._session = session

    @property
    def goal_id(self):
        return self._session.reported_uuid

    @property
    def accepted(self):
        return bool(self._session.accepted)

    def get_result_async(self):
        return self._session.result_future

    def cancel_goal_async(self):
        return self._session.server._cancel_goal(self._session)

    @property
    def cancel_calls(self):
        return self._session.cancel_calls

    def __repr__(self):
        return f"FakeGoalHandle({self._session.goal_uuid_hex}, accepted={self.accepted})"


@dataclasses.dataclass
class GoalSession:
    """Server-side state of one goal, and the ``NativeAction.sent[i]`` element."""

    server: object = dataclasses.field(repr=False, default=None)
    goal_uuid: object = None
    goal_uuid_hex: str = ""
    reported_uuid: object = None
    request: object = None
    payload: dict = dataclasses.field(default_factory=dict)
    script: Script = dataclasses.field(default_factory=Script)
    feedback_callback: object = None
    ack_future: Future = dataclasses.field(default_factory=Future)
    result_future: Future = dataclasses.field(default_factory=Future)
    cancel_future: Future = dataclasses.field(default_factory=Future)
    handle: object = None
    send_seq: int = 0
    send_index: int = -1
    frames_remaining: int = 0
    accepted: object = None
    ack_resolved: bool = False
    ack_failed: bool = False
    ack_delivered: bool = False
    result_resolved: bool = False
    result_failed: bool = False
    feedback_delivered: int = 0
    feedback_dropped: int = 0
    cancel_calls: int = 0
    cancel_state: str = "none"      # none -> requested -> accepted | rejected
    wire_open: bool = True
    destroyed: bool = False

    # -- names the existing test double uses (``NativeAction.sent`` elements) ----
    @property
    def goal_id(self):
        return self.goal_uuid

    @property
    def feedback(self):
        return self.feedback_callback

    @property
    def future(self):
        return self.ack_future

    # -- introspection ---------------------------------------------------
    @property
    def scenario(self):
        return str(self.script.scenario)

    def deliverable(self):
        """Whether a callback would still reach the local client right now."""
        return bool(self.wire_open and not self.destroyed)

    def state(self):
        return {
            "goal_uuid": self.goal_uuid_hex,
            "scenario": self.scenario,
            "send_seq": self.send_seq,
            "send_index": self.send_index,
            "frames_remaining": self.frames_remaining,
            "accepted": self.accepted,
            "ack_resolved": self.ack_resolved,
            "ack_delivered": self.ack_delivered,
            "result_resolved": self.result_resolved,
            "feedback_delivered": self.feedback_delivered,
            "feedback_dropped": self.feedback_dropped,
            "cancel_calls": self.cancel_calls,
            "cancel_state": self.cancel_state,
            "wire_open": self.wire_open,
            "reported_uuid": (self.reported_uuid.hex
                              if isinstance(self.reported_uuid, FakeUUID) else None),
        }


# --------------------------------------------------------------------------- #
# Facts
# --------------------------------------------------------------------------- #
@dataclasses.dataclass(frozen=True)
class SendFact:
    kind = "send"
    seq: int
    send_index: int
    goal_uuid_hex: str
    request: object
    payload: dict
    scenario: str
    thread_ident: int
    thread_name: str
    monotonic_ns: int
    server_ready: bool
    note: str = ""


@dataclasses.dataclass(frozen=True)
class AckFact:
    kind = "ack"
    seq: int
    goal_uuid_hex: str
    reported_uuid_hex: str
    accepted: object
    delivered: bool
    mismatch: bool
    frames_remaining: int
    thread_ident: int
    thread_name: str
    monotonic_ns: int


@dataclasses.dataclass(frozen=True)
class FeedbackFact:
    kind = "feedback"
    seq: int
    goal_uuid_hex: str
    payload: dict
    delivered: bool
    feedback_index: int
    thread_ident: int
    thread_name: str
    monotonic_ns: int


@dataclasses.dataclass(frozen=True)
class ResultFact:
    kind = "result"
    seq: int
    goal_uuid_hex: str
    status: int
    result: object
    delivered: bool
    late: bool
    thread_ident: int
    thread_name: str
    monotonic_ns: int


@dataclasses.dataclass(frozen=True)
class CancelFact:
    kind = "cancel"
    seq: int
    goal_uuid_hex: str
    stage: str          # "call" | "response"
    cancel_index: int
    return_code: object
    goals_canceling: tuple
    matched: bool
    thread_ident: int
    thread_name: str
    monotonic_ns: int


@dataclasses.dataclass(frozen=True)
class ServiceCallFact:
    kind = "service_call"
    seq: int
    request: object
    payload: dict
    thread_ident: int
    thread_name: str
    monotonic_ns: int


@dataclasses.dataclass(frozen=True)
class DestroyFact:
    kind = "destroy"
    seq: int
    thread_ident: int
    thread_name: str
    monotonic_ns: int
    note: str = ""


@dataclasses.dataclass(frozen=True)
class WireFact:
    kind = "wire"
    seq: int
    action: str          # "disconnect" | "reconnect" | "ready"
    value: bool
    thread_ident: int
    thread_name: str
    monotonic_ns: int


class FactLog:
    """Thread-safe, append-only record of everything the simulated endpoint saw."""

    def __init__(self):
        self._lock = threading.RLock()
        self._seq = 0
        self._facts = []

    # -- writing -----------------------------------------------------------
    def next_seq(self):
        with self._lock:
            self._seq += 1
            return self._seq

    def append(self, fact):
        with self._lock:
            self._facts.append(fact)
        return fact

    # -- reading -----------------------------------------------------------
    @property
    def facts(self):
        with self._lock:
            return tuple(self._facts)

    def of(self, fact_type):
        with self._lock:
            return tuple(item for item in self._facts if isinstance(item, fact_type))

    @property
    def sends(self):
        return self.of(SendFact)

    @property
    def acks(self):
        return self.of(AckFact)

    @property
    def feedbacks(self):
        return self.of(FeedbackFact)

    @property
    def results(self):
        return self.of(ResultFact)

    @property
    def cancels(self):
        """Cancel *calls* only; responses are :attr:`cancel_responses`."""
        return tuple(item for item in self.of(CancelFact) if item.stage == "call")

    @property
    def cancel_responses(self):
        return tuple(item for item in self.of(CancelFact) if item.stage == "response")

    @property
    def destroys(self):
        return self.of(DestroyFact)

    @property
    def wires(self):
        return self.of(WireFact)

    @property
    def last_seq(self):
        with self._lock:
            return self._seq

    def sends_of(self, goal_uuid):
        target = goal_uuid_hex(goal_uuid)
        return tuple(item for item in self.sends if item.goal_uuid_hex == target)

    def cancels_of(self, goal_uuid):
        target = goal_uuid_hex(goal_uuid)
        return tuple(item for item in self.cancels if item.goal_uuid_hex == target)

    def summary(self):
        return {
            "seq": self.last_seq,
            "sends": len(self.sends),
            "acks": len(self.acks),
            "feedbacks": len(self.feedbacks),
            "results": len(self.results),
            "cancels": len(self.cancels),
            "cancel_responses": len(self.cancel_responses),
            "destroys": len(self.destroys),
            "wires": len(self.wires),
        }

    # -- assertions (usable from unittest and from selfcheck alike) --------
    def assert_send_count(self, expected, *, message=""):
        actual = len(self.sends)
        if actual != expected:
            raise AssertionError(
                message or f"expected {expected} native send(s), saw {actual}: "
                           f"{[item.goal_uuid_hex for item in self.sends]}")

    def assert_no_new_sends(self, after_seq=0, *, message=""):
        late = tuple(item for item in self.sends if item.seq > after_seq)
        if late:
            raise AssertionError(
                message or f"{len(late)} new native send(s) after seq {after_seq}: "
                           f"{[item.goal_uuid_hex for item in late]}")

    def assert_single_uuid(self, expected_hex, *, message=""):
        seen = sorted({item.goal_uuid_hex for item in self.sends})
        if seen != [expected_hex]:
            raise AssertionError(
                message or f"native send uuids {seen} != expected [{expected_hex}]")

    def assert_request_unchanged(self, send_index, expected_payload, *, message=""):
        fact = self.sends[send_index]
        if fact.payload != expected_payload:
            raise AssertionError(
                message or f"recorded request {fact.payload} != expected {expected_payload}")
        return fact.request


def _plain(value):
    """JSON-friendly projection; never raises on exotic objects."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).hex()
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _plain(item) for key, item in value.items()}
    return describe_payload(value)


def describe_payload(value, *, depth=0):
    """Best-effort immutable description of a request/goal (never a live reference)."""
    if depth > 4:
        return {"repr": repr(value)}
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).hex()
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _plain(item) for key, item in value.items()}
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {field.name: _plain(getattr(value, field.name))
                for field in dataclasses.fields(value)}
    attributes = getattr(value, "__dict__", None)
    if isinstance(attributes, dict):
        return {str(key): _plain(item) for key, item in attributes.items()
                if not str(key).startswith("_")}
    slots = getattr(type(value), "__slots__", None)
    if slots:
        if isinstance(slots, str):
            slots = (slots,)
        return {str(key): _plain(getattr(value, key, None)) for key in slots}
    return {"repr": repr(value)}


# --------------------------------------------------------------------------- #
# The fake action client (what ``_CommandPort.native`` points at)
# --------------------------------------------------------------------------- #
class FakeActionClient:
    """Mirror of ``rclpy.action.ActionClient`` for the operations the product uses.

    ``sent`` is the same list-of-records shape as ``tests/test_ros2_command_clients.py
    ::NativeAction.sent`` so assertions written against that double keep working.
    """

    def __init__(self, server, *, name=""):
        self.server = server
        self.name = name
        self.destroyed = False

    @property
    def sent(self):
        return list(self.server.sessions)

    def server_is_ready(self):
        return bool(self.server.ready and not self.destroyed and not self.server.closed)

    def send_goal_async(self, request, *, goal_uuid, feedback_callback):
        """Exactly the product's keyword signature (plugin_api.py:810-812, 846-848)."""
        if self.destroyed:
            raise FakeTransportError("send on a destroyed action client")
        return self.server.handle_send(request, goal_uuid=goal_uuid,
                                       feedback_callback=feedback_callback)

    def destroy(self):
        if self.destroyed:
            return
        self.destroyed = True
        self.server._record_destroy(note=self.name)
        self.server.notify()

    def __repr__(self):
        return f"FakeActionClient({self.name or 'unnamed'}, destroyed={self.destroyed})"


class FakeActionServer:
    """Scriptable server side of the action seam."""

    def __init__(self, *, name="fake-action-server", barrier=None, injector=None,
                 ready=True, default_scenario=Scenario.ACCEPT):
        self.name = name
        self.barrier = barrier or NOTIFIER
        self.injector = injector or CrashInjector(barrier=self.barrier)
        self.ready = bool(ready)
        self.closed = False
        self.facts = FactLog()
        self._lock = threading.RLock()
        self._sessions = {}
        self._order = []
        self._by_uuid = {}
        self._by_index = {}
        self._queue = deque()
        self._default = make_script(default_scenario)
        self._steps = 0
        self._send_count = 0

    # -- lifecycle --------------------------------------------------------
    def notify(self):
        self.barrier.notify()
        if self.barrier is not NOTIFIER:
            NOTIFIER.notify()

    def close(self):
        with self._lock:
            self.closed = True
        self._record_wire("disconnect", False)
        self.notify()

    def client(self, *, name=""):
        return FakeActionClient(self, name=name)

    # -- scripting --------------------------------------------------------
    def set_default(self, scenario=Scenario.ACCEPT, *, frames=None, note=""):
        self._default = make_script(scenario, frames=frames, note=note)
        self.notify()
        return self._default

    def script(self, scenario=Scenario.ACCEPT, *, frames=None, note="",
               for_uuid=None, for_index=None, result_status=4, result=None,
               return_code=None, goals_canceling=None):
        """Attach a script to one goal uuid, one send index, or the next send in line."""
        script = make_script(scenario, frames=frames, note=note,
                             result_status=result_status, result=result,
                             return_code=return_code, goals_canceling=goals_canceling)
        with self._lock:
            if for_uuid is not None:
                self._by_uuid[goal_uuid_hex(for_uuid)] = script
            elif for_index is not None:
                self._by_index[int(for_index)] = script
            else:
                self._queue.append(script)
        self.notify()
        return script

    def script_next(self, scenario=Scenario.ACCEPT, *, frames=None, note="", **kwargs):
        return self.script(scenario, frames=frames, note=note, **kwargs)

    def clear_scripts(self):
        with self._lock:
            self._by_uuid.clear()
            self._by_index.clear()
            self._queue.clear()
        self.notify()
        return self

    def _script_for(self, uuid_hex, index):
        with self._lock:
            script = self._by_uuid.get(uuid_hex)
            if script is None:
                script = self._by_index.get(index)
            if script is None and self._queue:
                script = self._queue.popleft()
            return script or self._default

    # -- native-entry path ------------------------------------------------
    def handle_send(self, request, *, goal_uuid, feedback_callback):
        """Record the send, fire the uncertain window, then hand back the ack future."""
        try:
            uuid_hex = goal_uuid_hex(goal_uuid)
        except ScriptError:
            uuid_hex = "<invalid-goal-uuid>"
        try:
            owned = copy.deepcopy(request)
            payload = describe_payload(owned)
        except Exception as exc:  # a request that cannot be copied is itself a fact
            owned, payload = None, {"deepcopy_failed": f"{type(exc).__name__}: {exc}"}
        with self._lock:
            self._send_count += 1
            index = self._send_count - 1
            script = self._script_for(uuid_hex, index)
            session = GoalSession(server=self, goal_uuid=goal_uuid,
                                  goal_uuid_hex=uuid_hex, reported_uuid=goal_uuid,
                                  request=owned, payload=payload, script=script,
                                  feedback_callback=feedback_callback,
                                  send_index=index,
                                  frames_remaining=int(script.frames),
                                  send_seq=self.facts.last_seq + 1)
            session.handle = FakeGoalHandle(session)
            self._sessions[uuid_hex] = session
            self._order.append(uuid_hex)
        self.facts.append(SendFact(
            seq=self.facts.next_seq(), send_index=index, goal_uuid_hex=uuid_hex,
            request=owned, payload=payload, scenario=str(script.scenario),
            thread_ident=threading.get_ident(),
            thread_name=threading.current_thread().name,
            monotonic_ns=time.monotonic_ns(), server_ready=bool(self.ready),
            note=script.note))
        # Window 2: the native call has been entered; the goal may already be on the
        # wire and no local persistence can be assumed.  A blocked injector here is
        # exactly the "sent or not, we do not know" moment.
        self.injector.checkpoint(
            CrashWindow.SEND_UNCERTAIN, goal_uuid=uuid_hex, send_index=index,
            scenario=str(script.scenario), request=payload)
        self.notify()
        if str(script.scenario) == Scenario.SEND_FAILURE:
            raise FakeTransportError(
                "scripted transport failure after entering send_goal_async")
        return session.ack_future

    # -- deterministic advance -------------------------------------------
    def advance(self, steps=1):
        """Run ``steps`` deterministic advance points; return one report per point.

        One point (a) resolves every pending acknowledgement in send order -- a
        ``delayed_accept(frames=n)`` goal becomes acknowledgeable on point ``n`` -- and
        then (b) resolves every pending cancel response.
        """
        reports = []
        for _ in range(int(steps)):
            reports.append(self._advance_once())
        return reports

    def advance_async(self, steps=1, *, name="fake-advance"):
        """Run :meth:`advance` on a daemon thread and return that thread.

        Needed when a crash checkpoint is armed in ``block`` mode: the advancing thread
        is the one that parks at the window.
        """
        thread = threading.Thread(target=self.advance, kwargs={"steps": steps},
                                  name=name, daemon=True)
        thread.start()
        return thread

    def _advance_once(self):
        with self._lock:
            self._steps += 1
            step_index = self._steps
            order = list(self._order)
        report = {"step": step_index, "acks": [], "cancels": []}
        for uuid_hex in order:
            session = self._sessions.get(uuid_hex)
            if session is None or session.ack_resolved or session.ack_failed:
                continue
            if session.frames_remaining > 0:
                session.frames_remaining -= 1
            if session.frames_remaining == 0:
                self._resolve_ack(session)
                report["acks"].append(uuid_hex)
        for uuid_hex in order:
            session = self._sessions.get(uuid_hex)
            if session is None or session.cancel_state != "requested":
                continue
            if session.cancel_future.done():
                continue
            self._resolve_cancel(session)
            report["cancels"].append(uuid_hex)
        self.notify()
        return report

    # -- acknowledgement -------------------------------------------------
    def resolve_ack(self, goal_uuid, *, accepted=None, force=False):
        """Resolve the acknowledgement immediately (bypassing ``frames``)."""
        session = self._session(goal_uuid)
        if session.ack_resolved or session.ack_failed:
            raise ScriptError(f"ack for {session.goal_uuid_hex} already settled")
        if session.frames_remaining > 0 and not force:
            raise ScriptError(
                f"ack for {session.goal_uuid_hex} still has "
                f"{session.frames_remaining} delayed frame(s); use advance() or force=True")
        with self._lock:
            session.frames_remaining = 0
        if accepted is not None:
            session.script = dataclasses.replace(
                session.script,
                scenario=Scenario.REJECT if not accepted else session.script.scenario)
        self._resolve_ack(session)
        return session.state()

    def _resolve_ack(self, session):
        if session.ack_resolved or session.ack_failed:
            return
        scenario = session.scenario
        session.accepted = scenario != Scenario.REJECT
        session.ack_resolved = True
        if scenario == Scenario.MISMATCH_ACK:
            session.reported_uuid = FakeUUID(uuid.uuid4().hex)
        mismatch = (goal_uuid_hex(session.reported_uuid) != session.goal_uuid_hex)
        # ``disconnect``: the server accepted, but the local link is already gone, so
        # no callback is delivered and the local ack future must stay pending.
        deliver = session.deliverable() and scenario != Scenario.DISCONNECT
        # Window 3: the server has accepted the goal; the local acknowledgement future
        # has NOT been resolved, so the product's ``_goal_done`` never ran.
        self.injector.checkpoint(
            CrashWindow.SERVER_ACCEPTED_LOCAL_UNSAVED,
            goal_uuid=session.goal_uuid_hex, accepted=session.accepted,
            scenario=scenario, send_index=session.send_index)
        self.facts.append(AckFact(
            seq=self.facts.next_seq(), goal_uuid_hex=session.goal_uuid_hex,
            reported_uuid_hex=goal_uuid_hex(session.reported_uuid),
            accepted=session.accepted, delivered=bool(deliver), mismatch=bool(mismatch),
            frames_remaining=session.frames_remaining,
            thread_ident=threading.get_ident(),
            thread_name=threading.current_thread().name,
            monotonic_ns=time.monotonic_ns()))
        if deliver:
            session.ack_delivered = True
            if not session.ack_future.done():
                session.ack_future.set_result(session.handle)
        if scenario == Scenario.DISCONNECT:
            self._close_wire(reason="scripted disconnect at acknowledgement")
        self.notify()

    def fail_ack(self, goal_uuid, exc):
        session = self._session(goal_uuid)
        if session.ack_resolved or session.ack_failed:
            raise ScriptError(f"ack for {session.goal_uuid_hex} already settled")
        session.ack_failed = True
        if not session.ack_future.done():
            session.ack_future.set_exception(exc)
        self.notify()
        return session.state()

    # -- feedback --------------------------------------------------------
    def emit_feedback(self, goal_uuid, payload, *, force=False):
        """Deliver one feedback packet, or record the drop when the script drops it."""
        session = self._session(goal_uuid)
        deliver = bool(session.deliverable()
                       and (force or session.scenario != Scenario.DROP_FEEDBACK))
        index = (session.feedback_delivered if deliver else session.feedback_dropped)
        self.facts.append(FeedbackFact(
            seq=self.facts.next_seq(), goal_uuid_hex=session.goal_uuid_hex,
            payload=describe_payload(payload), delivered=deliver,
            feedback_index=index, thread_ident=threading.get_ident(),
            thread_name=threading.current_thread().name,
            monotonic_ns=time.monotonic_ns()))
        if deliver:
            session.feedback_delivered += 1
            callback = session.feedback_callback
            if callback is not None:
                callback(FeedbackPacket(feedback=payload))
        else:
            session.feedback_dropped += 1
        self.notify()
        return deliver

    # -- result ----------------------------------------------------------
    def resolve_result(self, goal_uuid, *, status=4, result=None, force=False,
                       late=False):
        """Resolve the terminal result, or record the drop when the script drops it.

        ``late=True`` is the ``late_result_after_unknown`` case: the local side has
        already declared the outcome unknown, and the server hands the result over
        afterwards anyway.  A late result is always delivered -- the point of the
        scenario is precisely that a callback arrives when it no longer helps.
        """
        session = self._session(goal_uuid)
        if session.result_resolved or session.result_failed:
            raise ScriptError(f"result for {session.goal_uuid_hex} already settled")
        deliver = bool(session.deliverable()
                       and (force or late or session.scenario != Scenario.DROP_RESULT))
        owned = copy.deepcopy(result)
        # Window 4: the server produced the result; the local ``_result_done`` has not
        # consumed it, so nothing can be claimed locally about success.
        self.injector.checkpoint(
            CrashWindow.RESULT_RETURNED_LOCAL_UNSAVED,
            goal_uuid=session.goal_uuid_hex, status=int(status),
            scenario=session.scenario, late=bool(late))
        self.facts.append(ResultFact(
            seq=self.facts.next_seq(), goal_uuid_hex=session.goal_uuid_hex,
            status=int(status), result=owned, delivered=deliver, late=bool(late),
            thread_ident=threading.get_ident(),
            thread_name=threading.current_thread().name,
            monotonic_ns=time.monotonic_ns()))
        session.result_resolved = True
        if deliver and not session.result_future.done():
            session.result_future.set_result(ActionResult(status=int(status), result=owned))
        self.notify()
        return deliver

    def fail_result(self, goal_uuid, exc):
        session = self._session(goal_uuid)
        if session.result_resolved or session.result_failed:
            raise ScriptError(f"result for {session.goal_uuid_hex} already settled")
        session.result_failed = True
        if not session.result_future.done():
            session.result_future.set_exception(exc)
        self.notify()
        return session.state()

    # -- cancel ----------------------------------------------------------
    def _cancel_goal(self, session):
        """``cancel_goal_async`` on the handle: record the call, return its future."""
        session.cancel_calls += 1
        session.cancel_state = "requested"
        self.facts.append(CancelFact(
            seq=self.facts.next_seq(), goal_uuid_hex=session.goal_uuid_hex,
            stage="call", cancel_index=session.cancel_calls - 1, return_code=None,
            goals_canceling=(), matched=False,
            thread_ident=threading.get_ident(),
            thread_name=threading.current_thread().name,
            monotonic_ns=time.monotonic_ns()))
        self.notify()
        return session.cancel_future

    def resolve_cancel(self, goal_uuid, *, return_code=None, goals_canceling=None,
                       force=False):
        """Resolve the pending cancel response immediately."""
        session = self._session(goal_uuid)
        if session.cancel_state not in ("requested", "none"):
            raise ScriptError(
                f"cancel for {session.goal_uuid_hex} already settled "
                f"({session.cancel_state})")
        if session.cancel_state == "none" and not force:
            raise ScriptError(
                f"cancel for {session.goal_uuid_hex} was never requested; use force=True")
        if return_code is None:
            return_code = session.script.return_code
        self._resolve_cancel(session, return_code=int(return_code),
                             goals_canceling=goals_canceling)
        return session.state()

    def _resolve_cancel(self, session, *, return_code=None, goals_canceling=None):
        if return_code is None:
            return_code = session.script.return_code
        return_code = int(return_code)
        scenario = session.scenario
        if scenario == Scenario.CANCEL_FAIL:
            return_code = 1 if return_code == 0 else return_code
            goals_canceling = ()
        elif goals_canceling is None:
            goals_canceling = (session.handle,) if return_code == 0 else ()
        entries, hexes, matched = [], [], False
        for item in tuple(goals_canceling or ()):
            text = goal_uuid_hex(item)
            # ``return_code == 0`` must carry real ``GoalInfo`` rows: the product reads
            # ``item.goal_id.uuid`` on each entry (plugin_api.py:912).
            entry = item if isinstance(item, FakeGoalInfo) else FakeGoalInfo(
                goal_id=FakeUUID(text))
            entries.append(entry)
            hexes.append(text)
            matched = matched or text == session.goal_uuid_hex
        session.cancel_state = "accepted" if return_code == 0 and matched else "rejected"
        self.facts.append(CancelFact(
            seq=self.facts.next_seq(), goal_uuid_hex=session.goal_uuid_hex,
            stage="response", cancel_index=session.cancel_calls - 1,
            return_code=return_code, goals_canceling=tuple(hexes), matched=bool(matched),
            thread_ident=threading.get_ident(),
            thread_name=threading.current_thread().name,
            monotonic_ns=time.monotonic_ns()))
        if not session.cancel_future.done():
            session.cancel_future.set_result(CancelResponse(
                return_code=return_code, goals_canceling=tuple(entries)))
        self.notify()

    # -- wire / readiness ------------------------------------------------
    def _close_wire(self, *, reason="wire_closed"):
        with self._lock:
            sessions = tuple(self._sessions.values())
            for session in sessions:
                session.wire_open = False
            self.ready = False
        self._record_wire("disconnect", False)
        self.notify()
        return {"reason": reason,
                "goals": [session.goal_uuid_hex for session in sessions]}

    def disconnect(self, *, reason="wire_closed"):
        """The local link is gone; no later callback is delivered for existing goals."""
        return self._close_wire(reason=reason)

    def reconnect(self):
        with self._lock:
            self.ready = True
        self._record_wire("reconnect", True)
        self.notify()
        return {"ready": True}

    def set_ready(self, ready):
        with self._lock:
            self.ready = bool(ready)
        self._record_wire("ready", bool(ready))
        self.notify()
        return self.ready

    def _record_wire(self, action, value):
        self.facts.append(WireFact(
            seq=self.facts.next_seq(), action=action, value=bool(value),
            thread_ident=threading.get_ident(),
            thread_name=threading.current_thread().name,
            monotonic_ns=time.monotonic_ns()))

    def _record_destroy(self, *, note=""):
        self.facts.append(DestroyFact(
            seq=self.facts.next_seq(), thread_ident=threading.get_ident(),
            thread_name=threading.current_thread().name,
            monotonic_ns=time.monotonic_ns(), note=note))

    # -- introspection ---------------------------------------------------
    def _session(self, value):
        if isinstance(value, GoalSession):
            return value
        if isinstance(value, FakeGoalHandle):
            return value._session
        target = goal_uuid_hex(value)
        try:
            return self._sessions[target]
        except KeyError:
            raise ScriptError(f"no goal session for {target}") from None

    def session(self, goal_uuid):
        return self._session(goal_uuid)

    @property
    def sessions(self):
        with self._lock:
            return tuple(self._sessions[key] for key in self._order
                         if key in self._sessions)

    @property
    def steps(self):
        with self._lock:
            return self._steps

    def state(self):
        return {"name": self.name, "ready": self.ready, "closed": self.closed,
                "steps": self.steps, "facts": self.facts.summary(),
                "sessions": [session.state() for session in self.sessions]}


# --------------------------------------------------------------------------- #
# Service seam (the same ports object also binds a Stop service)
# --------------------------------------------------------------------------- #
class FakeServiceClient:
    """Mirror of ``rclpy.Client`` for ``service_is_ready`` / ``call_async``."""

    def __init__(self, server, *, name=""):
        self.server = server
        self.name = name
        self.destroyed = False

    def service_is_ready(self):
        return bool(self.server.ready and not self.destroyed)

    def call_async(self, request):
        if self.destroyed:
            raise FakeTransportError("call on a destroyed service client")
        return self.server.handle_call(request)

    def destroy(self):
        self.destroyed = True


class FakeServiceServer:
    """Tiny scripted service endpoint: respond, drop the response, or fail."""

    def __init__(self, *, name="fake-stop-service", barrier=None, ready=True):
        self.name = name
        self.barrier = barrier or NOTIFIER
        self.ready = bool(ready)
        self.calls = []
        self._pending = []
        self._lock = threading.Lock()
        self._seq = 0

    def notify(self):
        self.barrier.notify()

    def client(self, *, name=""):
        return FakeServiceClient(self, name=name)

    def handle_call(self, request):
        owned = copy.deepcopy(request)
        with self._lock:
            self._seq += 1
            future = Future()
            self._pending.append((future, owned))
            index = len(self._pending) - 1
        self.calls.append(ServiceCallFact(
            seq=self._seq, request=owned, payload=describe_payload(owned),
            thread_ident=threading.get_ident(),
            thread_name=threading.current_thread().name,
            monotonic_ns=time.monotonic_ns()))
        self.notify()
        return future

    def respond(self, index=-1, *, response=None):
        with self._lock:
            future, _ = self._pending[index]
        if not future.done():
            future.set_result(response if response is not None
                              else SimpleNamespace(ok=True))
        self.notify()

    def drop_response(self, index=-1):
        """Leave the future pending forever: the caller must time out, not guess."""
        with self._lock:
            return self._pending[index][0]

    def fail(self, index=-1, exc=None):
        with self._lock:
            future, _ = self._pending[index]
        if not future.done():
            future.set_exception(exc or FakeTransportError("scripted service failure"))
        self.notify()


# --------------------------------------------------------------------------- #
# Adapter helper: binds a fake server to declared ports (no product import)
# --------------------------------------------------------------------------- #
def default_action_type():
    """``message_type`` stand-in exposing ``.Goal`` like a ROS action class."""

    class Goal:
        def __init__(self):
            self.positions = [0.1, 0.2, 0.3]

        def __repr__(self):
            return f"Goal(positions={self.positions!r})"

    return SimpleNamespace(Goal=Goal)


def default_service_type():
    """``message_type`` stand-in exposing ``.Request`` like a ROS service class."""

    class Request:
        def __init__(self):
            self.reason = "operator_stop"

        def __repr__(self):
            return f"Request(reason={self.reason!r})"

    return SimpleNamespace(Request=Request)


class FakeCommandAdapter:
    """Duck-typed environment adapter binding :class:`FakeActionServer` to ports.

    Mirrors ``tests/test_ros2_command_clients.py::CommandAdapter`` (attach / detach /
    close / status / graph) but imports nothing from the product.  Promote it into
    ``repo/tests`` together with the fake when the contract is frozen.
    """

    def __init__(self, *, server=None, service_server=None, action_type=None,
                 service_type=None, name="fake-adapter"):
        self.name = name
        self.server = server or FakeActionServer()
        self.service_server = service_server or FakeServiceServer()
        self.action_type = action_type or default_action_type()
        self.service_type = service_type or default_service_type()
        self.ports = []
        self.closed = False

    def start(self):
        self.closed = False

    def attach(self, port, generation):
        if not port.binding["enabled"]:
            port.unavailable()
            return None
        action = port.declaration["direction"] == "action"
        port.native = (self.server.client(name=port.declaration["id"]) if action
                       else self.service_server.client(name=port.declaration["id"]))
        port.message_type = self.action_type if action else self.service_type
        port.generation = generation
        port.renew_binding_generation()
        port.mark_bound()
        port.state = "ready"
        if port not in self.ports:
            self.ports.append(port)
        return port.native

    def detach(self, port):
        native = getattr(port, "native", None)
        if native is not None and hasattr(native, "destroy"):
            native.destroy()
        port.unavailable()
        if port in self.ports:
            self.ports.remove(port)

    def close(self, reason="adapter closed"):
        for port in list(self.ports):
            self.detach(port)
        self.closed = True

    def status(self):
        return {"health": "ok", "active": not self.closed, "name": self.name}

    def graph(self):
        return {"nodes": [], "topics": [], "source": "fake"}


# --------------------------------------------------------------------------- #
# Workspace-local scratch directory
# --------------------------------------------------------------------------- #
class workspace_tmpdir:
    """A scratch directory under the workspace that the DSH sandbox allows.

    ``tempfile.TemporaryDirectory`` cannot be used here: this sandbox denies the
    ``chmod`` its finalizer performs, so cleanup raises ``PermissionError`` after the
    test body succeeded.  This context manager creates a uniquely named directory and
    removes it on a best-effort basis -- a leftover directory is harmless, a spurious
    exception is not.
    """

    def __init__(self, base=None, prefix="b03tmp-", keep=False):
        if base is None:
            # Never write scratch state inside the repository tree: keep it in the
            # interpreter's temp root, created with ``os.makedirs`` (default DACL) so
            # the DSH sandbox does not deny the child writes.
            import tempfile as _tempfile
            base = os.path.join(_tempfile.gettempdir(), "b03-simulation")
        self.base = base
        self.prefix = prefix
        self.keep = keep
        self.path = None

    def __enter__(self):
        os.makedirs(self.base, exist_ok=True)
        self.path = os.path.join(self.base, self.prefix + uuid.uuid4().hex[:12])
        os.makedirs(self.path, exist_ok=True)
        return self.path

    def __exit__(self, exc_type, exc, tb):
        if self.path and not self.keep:
            import shutil
            shutil.rmtree(self.path, ignore_errors=True)
        return False
