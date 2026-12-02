import sqlite3

import pytest

from astrbot_ex.core.actions.ledger import ActionLedger
from astrbot_ex.jetmax_language.owners import Job


@pytest.mark.parametrize("legacy", ["b03", "b06"])
def test_union_of_ledger_migrations_preserves_rows(legacy):
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE TABLE commands (command_id TEXT PRIMARY KEY, task_id TEXT)")
        db.execute("CREATE TABLE events (event_id TEXT)")
        db.execute("CREATE TABLE stop_evidence (reference TEXT)")
        db.execute("CREATE TABLE terminal_snapshots (snapshot_id TEXT)")
        if legacy == "b03":
            db.execute("ALTER TABLE stop_evidence ADD COLUMN scope_json TEXT")
            db.execute("ALTER TABLE terminal_snapshots ADD COLUMN target_refs_json TEXT")
        else:
            db.execute("ALTER TABLE events ADD COLUMN recorded_ns INTEGER")
            db.execute("ALTER TABLE events ADD COLUMN clock_epoch TEXT")
        db.execute("INSERT INTO events(event_id) VALUES ('physical-event')")
        db.execute("INSERT INTO terminal_snapshots(snapshot_id) VALUES ('physical-snapshot')")
        ActionLedger.ensure_columns(db)
        ActionLedger.ensure_columns(db)
        assert db.execute("SELECT event_id,recorded_ns,clock_epoch FROM events").fetchone() == ("physical-event",None,None)
        assert db.execute("SELECT snapshot_id FROM terminal_snapshots").fetchone() == ("physical-snapshot",)
        db.execute("SELECT scope_json FROM stop_evidence")
        db.execute("SELECT target_refs_json FROM terminal_snapshots")


@pytest.mark.parametrize("stop", [True, False])
def test_velocity_path_refuses_before_acquiring_any_ros_handle(stop):
    job = Job.__new__(Job)
    with pytest.raises(ValueError, match="controlled_velocity_unavailable"):
        job.velocity((0., 0., 0.), stop=stop)
