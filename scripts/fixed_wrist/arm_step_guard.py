"""Per-goal telemetry adapter for the field step client, including legacy ABI."""
from types import SimpleNamespace
try:
    from jetmax_joint_nodes.arm_progress import arm_progress
except ImportError:  # Legacy overlay uses the identical bundled helper.
    from arm_progress import arm_progress


class ArmStepGuard:
    def __init__(self, goal_id, origin, target, duration_ms, submitted, session):
        self.goal_id, self.session, self.submitted = goal_id, session, submitted
        self.startup_limit = min(3.6, duration_ms / 1000 + .4)
        self.op = SimpleNamespace(origin_raw=origin, target=target, duration_ms=duration_ms,
                                  sent_at=None, best_progress=0, progress_at=0.)
        self.written = self.progress_at = self.problem = None
        self.progress = self.last_read_ns = 0

    def observe(self, now, msg):
        if getattr(msg, "session_id", None) != self.session:
            self.problem = "driver session changed"
            return
        if msg.goal_id != self.goal_id or not msg.command_written or msg.target_raw != self.op.target:
            return
        if msg.backend != 'real' or not msg.feedback_valid or msg.error:
            return
        if self.written is None:
            self.op.sent_at = self.written = now
            self.write_header = msg.published_at.sec * 10**9 + msg.published_at.nanosec
        ts = msg.received_at.sec * 10**9 + msg.received_at.nanosec
        if ts < self.write_header or ts <= self.last_read_ns:
            return
        self.last_read_ns = ts
        self.problem = self.problem or arm_progress(self.op,msg.position_raw,now,getattr(msg, "tolerance_raw", 5))
        self.progress, self.progress_at = self.op.best_progress, self.op.progress_at or None

    def check(self, now, raw):
        if self.problem:
            raise RuntimeError(self.problem)
        if self.written is None and now-self.submitted > 1.3:
            raise RuntimeError("No matching board write confirmation")
