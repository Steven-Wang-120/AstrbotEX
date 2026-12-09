"""Transactional EX search records. A B07 owner writes, the bound control route reads."""
import base64
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import time
import uuid

from astrbot_ex.jetmax_language.skills import wire_ref
from .skills import canonical as canonical_bytes, digest


def _clock_epoch():
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip() or uuid.uuid4().hex
    except OSError:
        # Without a system boot ID only deadlines from this process are comparable.
        return uuid.uuid4().hex


_CLOCK_EPOCH = _clock_epoch()


def _frame_number(frame):
    if type(frame) is int:
        return frame
    if isinstance(frame, str) and frame.startswith("front-"):
        index = frame[6:]
        if index.isascii() and index.isdigit():
            return int(index)
    return None


class SearchArchive:
    def __init__(self, directory, *, max_bytes=128 * 1024 * 1024):
        root = Path(directory)
        root.mkdir(parents=True, exist_ok=True)
        self.path = root / "real_search_evidence.sqlite3"
        self.boot = _CLOCK_EPOCH
        self.max_bytes = max_bytes
        with closing(self._connect()) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS executions(id TEXT PRIMARY KEY, scope BLOB NOT NULL);
                CREATE TABLE IF NOT EXISTS scans(
                    execution TEXT NOT NULL REFERENCES executions(id), step TEXT NOT NULL,
                    config BLOB NOT NULL, result BLOB NOT NULL, expires REAL NOT NULL, boot TEXT NOT NULL,
                    PRIMARY KEY(execution,step));
                CREATE TABLE IF NOT EXISTS images(sha TEXT PRIMARY KEY, jpeg BLOB NOT NULL);
                CREATE TABLE IF NOT EXISTS assets(
                    execution TEXT NOT NULL, step TEXT NOT NULL, viewpoint TEXT NOT NULL, sha TEXT NOT NULL,
                    PRIMARY KEY(execution,step,viewpoint), FOREIGN KEY(sha) REFERENCES images(sha),
                    FOREIGN KEY(execution,step) REFERENCES scans(execution,step));
            """)
            if "boot" not in {r[1] for r in db.execute("PRAGMA table_info(scans)")}:
                db.execute("ALTER TABLE scans ADD COLUMN boot TEXT NOT NULL DEFAULT ''")

    def discard_history(self, executions=None):
        """Delete session-owned search evidence and unreferenced images atomically."""
        with closing(self._connect()) as db, db:
            if executions is None:
                for table in ("assets", "scans", "executions", "images"):
                    db.execute(f"DELETE FROM {table}")
            else:
                for execution in executions:
                    for table, column in (("assets","execution"),("scans","execution"),("executions","id")):
                        db.execute(f"DELETE FROM {table} WHERE {column}=?", (execution,))
                db.execute("DELETE FROM images WHERE NOT EXISTS (SELECT 1 FROM assets WHERE assets.sha=images.sha)")

    def _connect(self):
        db = sqlite3.connect(self.path)
        db.execute("PRAGMA foreign_keys=ON")
        return db

    @staticmethod
    def scope(connection_id, robot_id, route_ref, caller_ref):
        scope = (connection_id, robot_id, route_ref, caller_ref)
        if not all(wire_ref(x) for x in scope):
            raise ValueError("invalid_search_scope")
        return scope

    @staticmethod
    def _authorize(db, scope, execution):
        row = db.execute("SELECT scope FROM executions WHERE id=?", (execution,)).fetchone()
        if row is None or row[0] != canonical_bytes(scope):
            raise ValueError("execution_unavailable")

    def begin(self, scope, execution, step, config):
        if not all(wire_ref(v) for v in (execution, step)) or config["group"] not in ("A", "C"):
            raise ValueError("invalid_search_identity")
        self.scope(*scope)
        frozen = canonical_bytes(config)
        result = dict(execution_ref=execution, step_ref=step, group=config["group"],
                      scan_viewpoints_ref=config["params"]["scan_viewpoints_ref"],
                      target_query=config["params"]["target_query"], max_duration_ms=config["params"]["max_duration_ms"],
                      required_viewpoints=config["sequence"],
                      completed_viewpoints=[], search_outcome=None, reason=None, target_ref=None, views=[])
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT OR IGNORE INTO executions VALUES(?,?)", (execution, canonical_bytes(scope)))
            self._authorize(db, scope, execution)
            row = db.execute("SELECT config FROM scans WHERE execution=? AND step=?", (execution,step)).fetchone()
            if row:
                if row[0] != frozen:
                    raise ValueError("search_identity_conflict")
                return False
            count, = db.execute("SELECT COUNT(*) FROM scans WHERE execution=?", (execution,)).fetchone()
            if count >= 32:
                raise ValueError("too_many_search_steps")
            db.execute("INSERT INTO scans(execution,step,config,result,expires,boot) VALUES(?,?,?,?,?,?)", (execution, step, frozen, canonical_bytes(result),
                       time.monotonic() + config["params"]["max_duration_ms"] / 1000, self.boot))
            return True

    def _load(self, db, execution, step):
        row = db.execute("SELECT result,expires,boot FROM scans WHERE execution=? AND step=?", (execution,step)).fetchone()
        if not row:
            raise ValueError("search_step_unavailable")
        result = json.loads(row[0])
        if result["search_outcome"] is None and (row[2] != self.boot or time.monotonic() >= row[1]):
            result.update(search_outcome="incomplete", reason="producer_restarted" if row[2] != self.boot else "timeout")
            SearchArchive._save(db, execution, step, result)
        return result

    @staticmethod
    def _save(db, execution, step, result):
        db.execute("UPDATE scans SET result=? WHERE execution=? AND step=?",
                   (canonical_bytes(result), execution, step))

    def append(self, scope, execution, step, view, jpeg, matches):
        """Commit the picture, result and immutable reference together, before visiting the next pose."""
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            self._authorize(db, scope, execution)
            result = self._load(db, execution, step)
            if result["search_outcome"] is not None:
                return True
            prior = result["views"]
            if view["viewpoint_id"] != result["required_viewpoints"][len(prior)]:
                raise ValueError("unexpected_viewpoint")
            if prior:
                previous = prior[-1]
                if any(view[k] != previous[k] for k in
                       ("camera_id", "sensor_origin", "stream_id", "source_epoch", "detection_epoch")):
                    raise ValueError("visual_source_restarted")
                if previous.get("joint_source_epoch") != view.get("joint_source_epoch"):
                    raise ValueError("joint_source_restarted")
                number = _frame_number(view["frame_id"])
                last_number = _frame_number(previous["frame_id"])
                if (any(v["frame_id"] == view["frame_id"] for v in prior)
                        or min(view[k] - previous[k] for k in ("received_monotonic_ns","detection_monotonic_ns")) <= 0
                        or view["settled_monotonic_ns"] < max(previous[k] for k in
                               ("received_monotonic_ns", "detection_monotonic_ns", "measured_monotonic_ns"))
                        or number is not None and last_number is not None and number <= last_number):
                    raise ValueError("replayed_frame")
                def units(record):
                    return {k:j["unit"] for k,j in record["measured_joints"].items()}
                if units(previous) != units(view):
                    raise ValueError("joint_units_changed")
                if any(v["measured_joints"] == view["measured_joints"] for v in prior):
                    raise ValueError("repeated_measured_viewpoint")
            sha = view["asset_sha256"]
            if digest(jpeg) != sha:
                raise ValueError("asset_hash_mismatch")
            if not db.execute("SELECT 1 FROM images WHERE sha=?", (sha,)).fetchone():
                size, = db.execute("SELECT COALESCE(SUM(length(jpeg)),0) FROM images").fetchone()
                if size + len(jpeg) > self.max_bytes:
                    raise ValueError("search_archive_full")
                db.execute("INSERT INTO images VALUES(?,?)", (sha, jpeg))
            db.execute("INSERT INTO assets VALUES(?,?,?,?)", (execution, step, view["viewpoint_id"], sha))
            prior.append(view)
            result["completed_viewpoints"].append(view["viewpoint_id"])
            if len(matches) == 1:
                result.update(search_outcome="found", target_ref=matches[0])
            elif len(matches) > 1:
                result.update(search_outcome="ambiguous", reason="multiple_candidates", candidate_count=len(matches))
            elif len(prior) == len(result["required_viewpoints"]):
                result["search_outcome"] = "not_found"
            if len(canonical_bytes(result)) > 96 * 1024:
                raise ValueError("search_summary_over_budget")
            self._save(db, execution, step, result)
            return result["search_outcome"] is not None

    def interrupt(self, scope, execution, step, reason):
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            self._authorize(db, scope, execution)
            result = self._load(db, execution, step)
            if result["search_outcome"] is None:
                result.update(search_outcome="incomplete", reason=reason)
                self._save(db, execution, step, result)

    def step(self, scope, execution, step):
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            self._authorize(db, scope, execution)
            return self._load(db, execution, step)

    def projection(self, scope, execution, step=None):
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            self._authorize(db, scope, execution)
            rows = db.execute("SELECT step FROM scans WHERE execution=? ORDER BY rowid", (execution,)).fetchall()
            steps = [row[0] for row in rows]
            selected = step or steps[-1]
            result = self._load(db, execution, selected)
            config, = db.execute("SELECT config FROM scans WHERE execution=? AND step=?", (execution,selected)).fetchone()
        # Search completion describes this owner step. Parent execution/assessment belong to B06.
        return dict(execution_ref=execution, group=result["group"], current_step_ref=steps[-1],
                    state="search_observation" if result["search_outcome"] is None else "search_result",
                    frozen_versions=json.loads(config)["versions"], search_step_refs=steps,
                    search_outcome=result["search_outcome"], search_result=result)

    def chunk(self, scope, execution, request):
        if not isinstance(request, dict) or set(request) != {"step_ref","viewpoint_id","asset_sha256","offset","max_bytes"}:
            raise ValueError("invalid_asset_request")
        step, viewpoint, sha = request["step_ref"], request["viewpoint_id"], request["asset_sha256"]
        offset, limit = request["offset"], request["max_bytes"]
        if (not wire_ref(step) or not wire_ref(viewpoint) or not isinstance(sha,str) or len(sha) != 64
                or type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 49152):
            raise ValueError("invalid_asset_range")
        with closing(self._connect()) as db:
            self._authorize(db, scope, execution)
            row = db.execute("""SELECT length(jpeg),substr(jpeg,?,?) FROM assets JOIN images USING(sha)
                    WHERE execution=? AND step=? AND viewpoint=? AND sha=?""", (offset+1, limit, execution, step, viewpoint, sha)).fetchone()
        if not row:
            raise ValueError("asset_unavailable")
        total, data = row
        if offset >= total:
            raise ValueError("invalid_asset_offset")
        return {"asset_chunk": dict(step_ref=step, viewpoint_id=viewpoint, asset_sha256=sha, offset=offset, total_bytes=total,
                    bytes_base64=base64.b64encode(data).decode("ascii"), mime_type="image/jpeg",
                    eof=offset+len(data) == total)}

    def release_images(self, scope, execution, step):
        """Local retention hook. Call only after the upper feedback receipt is durable."""
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            self._authorize(db, scope, execution)
            if self._load(db, execution, step)["search_outcome"] is None:
                raise ValueError("search_running")
            db.execute("DELETE FROM assets WHERE execution=? AND step=?", (execution,step))
            db.execute("DELETE FROM images WHERE NOT EXISTS (SELECT 1 FROM assets WHERE assets.sha=images.sha)")
