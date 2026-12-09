"""Session retention for the action ledger. Only committed, settled rows are history."""
from __future__ import annotations

from pathlib import Path
import sqlite3

HISTORY_LIMIT = 10


def segment_journal_path(root: Path) -> Path:
    directory = root / "execution"
    legacy = directory / "ros_action_goals.sqlite3"
    current = directory / "segments.sqlite3"
    for path in (legacy, current):
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise RuntimeError(f"segment journal must be a regular file: {path}")
    if legacy.exists() and current.exists() and not legacy.samefile(current):
        raise RuntimeError("two segment journals present: select the authoritative journal before startup")
    return legacy if legacy.exists() else current


def install_command_history(conn):
    columns = {row[1] for row in conn.execute("PRAGMA table_info(commands)")}
    if "settled" not in columns:
        conn.execute("ALTER TABLE commands ADD COLUMN settled INTEGER NOT NULL DEFAULT 0")
        # Old releases only committed a stop_evidence row after positive proof.
        # Never classify a reservation or a proofless uncertain outcome as history.
        conn.execute("""UPDATE commands SET settled=1
            WHERE NOT EXISTS (SELECT 1 FROM resources r WHERE r.command_id=commands.command_id)
              AND (status IN ('succeeded','rejected') OR
                   (status IN ('canceled','unknown','timed_out','failed') AND EXISTS
                    (SELECT 1 FROM stop_evidence s WHERE s.command_id=commands.command_id
                     AND length(s.source)>0 AND length(s.reference)>0)))""")
    conn.execute("CREATE INDEX IF NOT EXISTS commands_settled_seq ON commands(settled,event_seq)")
    if "latest_event_id" not in columns:
        for name, kind in (("latest_event_id", "TEXT"), ("latest_recorded_ns", "INTEGER"),
                           ("latest_clock_epoch", "TEXT")):
            conn.execute(f"ALTER TABLE commands ADD COLUMN {name} {kind}")
        conn.execute("""UPDATE commands SET (latest_event_id,latest_recorded_ns,latest_clock_epoch)=
            (SELECT event_id,recorded_ns,clock_epoch FROM events WHERE event_seq=commands.event_seq)""")
    conn.execute("""CREATE TEMP TRIGGER IF NOT EXISTS retain_latest_fact AFTER INSERT ON events
        BEGIN UPDATE commands SET latest_event_id=NEW.event_id,latest_recorded_ns=NEW.recorded_ns,
            latest_clock_epoch=NEW.clock_epoch WHERE command_id=NEW.command_id; END""")


def prune_commands(conn, keep, segments_attached):
    # An unresolved child may still need its parent's identity/proof for recovery.
    if segments_attached:
        # The parent owns the ability to reuse a child goal. Never forget a child of
        # live work just because another parent completed ten more commands.
        conn.execute("CREATE TEMP TABLE IF NOT EXISTS old_segments(p TEXT,s TEXT,PRIMARY KEY(p,s))")
        conn.execute("""INSERT INTO old_segments SELECT s.parent_id,s.segment_id FROM segments_db.segments s
            LEFT JOIN commands c ON c.command_id=s.parent_id WHERE s.settled=1 AND (c.settled=1 OR c.command_id IS NULL)
            ORDER BY s.insert_seq DESC LIMIT -1 OFFSET ?""", (keep,))
        for table in ("reviews","segments"):
            conn.execute(f"DELETE FROM segments_db.{table} WHERE (parent_id,segment_id) IN (SELECT p,s FROM old_segments)")
        conn.execute("DELETE FROM old_segments")
    guard = ("AND NOT EXISTS (SELECT 1 FROM segments_db.segments s WHERE "
             "s.parent_id=c.command_id AND s.settled=0)" if segments_attached else "")
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS expired_commands (id TEXT PRIMARY KEY)")
    conn.execute(f"""INSERT INTO expired_commands SELECT c.command_id FROM commands c
        WHERE c.settled=1 {guard} ORDER BY c.event_seq DESC LIMIT -1 OFFSET ?""", (keep,))
    if segments_attached:
        # A forgotten parent ID can be reused. Its settled children cannot suppress the new send.
        for table in ("reviews", "segments"):
            conn.execute(f"DELETE FROM segments_db.{table} WHERE parent_id IN (SELECT id FROM expired_commands)")
    for table in ("events", "terminal_snapshots", "stop_evidence", "commands"):
        conn.execute(f"DELETE FROM {table} WHERE command_id IN (SELECT id FROM expired_commands)")
    conn.execute("DELETE FROM expired_commands")
    conn.execute("DELETE FROM events WHERE event_seq <= "
                 "(SELECT event_seq FROM events ORDER BY event_seq DESC LIMIT 1 OFFSET ?)", (keep,))


def claim_session(root):
    directory = root / "execution"
    directory.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(directory / ".session-lock.sqlite3", timeout=0, check_same_thread=False)
    try:
        db.execute("BEGIN IMMEDIATE")
    except BaseException:
        db.close()
        raise
    return db
