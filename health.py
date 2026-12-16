"""Worker heartbeat and system facts for the dashboard (DASHBOARD_PLAN §7.1, §7.12)."""
from __future__ import annotations

import datetime as dt
import json
import shutil
import sqlite3
from contextlib import contextmanager
from pathlib import Path

import config
import db

HEARTBEAT_KEY = "worker_heartbeat"


@contextmanager
def _conn(conn: sqlite3.Connection | None):
    owned = conn is None
    active = conn or db.connect()
    try:
        yield active
    finally:
        if owned:
            active.close()


def write_heartbeat(now: str | None = None, *,
                    conn: sqlite3.Connection | None = None) -> str:
    stamp = now or db.now_utc()
    with _conn(conn) as active, active:
        active.execute(
            "INSERT INTO settings(key, value) VALUES(?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (HEARTBEAT_KEY, stamp),
        )
    return stamp


def heartbeat(*, conn: sqlite3.Connection | None = None) -> str | None:
    with _conn(conn) as active:
        row = active.execute("SELECT value FROM settings WHERE key=?",
                             (HEARTBEAT_KEY,)).fetchone()
        return str(row[0]) if row else None


def worker_state(now: str | None = None, *,
                 conn: sqlite3.Connection | None = None) -> tuple[str, str, int | None]:
    """``(level, message, age_seconds)``: ok <120s, warn <300s, fail when older or missing."""
    current = _parse(now) or dt.datetime.now(dt.timezone.utc)
    stamp = heartbeat(conn=conn)
    seen = _parse(stamp)
    if seen is None:
        return "fail", "Worker has never checked in", None
    age = max(0, int((current - seen).total_seconds()))
    if age < config.HEARTBEAT_OK_SECONDS:
        return "ok", f"Worker OK (last tick {age}s ago)", age
    if age < config.HEARTBEAT_WARN_SECONDS:
        return "warn", f"Heartbeat stale ({age}s ago)", age
    return "fail", f"Worker down (last heartbeat {age}s ago)", age


def background_activity(now: str | None = None, *,
                        conn: sqlite3.Connection | None = None) -> dict:
    """Human-readable worker/background activity for the header activity pill."""
    with _conn(conn) as active:
        level, message, age = worker_state(now, conn=active)
        items: list[str] = []
        try:
            rows = active.execute(
                "SELECT key, value FROM settings"
                " WHERE key LIKE 'job_progress:%' OR key LIKE 'diff_progress:%'").fetchall()
            for row in rows:
                try:
                    data = json.loads(row[1])
                except (TypeError, ValueError):
                    continue
                if not isinstance(data, dict) or data.get("state") not in ("queued", "running"):
                    continue
                job_id = str(row[0]).split(":", 1)[-1]
                if str(row[0]).startswith("job_progress:"):
                    position, total = data.get("position"), data.get("total")
                    progress = f" ({position or 0}/{total})" if total else ""
                    items.append(f"Converting job #{job_id}{progress}")
                else:
                    rows_read = data.get("rows")
                    extra = f" ({rows_read} rows)" if rows_read else ""
                    items.append(f"Computing diff for job #{job_id}{extra}")
            cmd_rows = active.execute(
                "SELECT kind, status, COUNT(*) AS n FROM commands"
                " WHERE status IN ('pending', 'running') GROUP BY kind, status").fetchall()
            for row in cmd_rows:
                state = "running" if row["status"] == "running" else "queued"
                count = int(row["n"] or 0)
                label = row["kind"] + (f" x{count}" if count > 1 else "")
                items.append(f"Command {label} ({state})")
            received = int(active.execute(
                "SELECT COUNT(*) FROM jobs WHERE status='received'").fetchone()[0] or 0)
            if received and not any(item.startswith("Converting") for item in items):
                items.append(f"Processing {received} received job(s)")
            pending_uploads = int(active.execute(
                "SELECT COUNT(*) FROM jobs WHERE status='approved'").fetchone()[0] or 0)
            if pending_uploads and not any(item.startswith("Publishing") for item in items):
                items.append(f"Publishing {pending_uploads} approved job(s)")
        except sqlite3.Error:
            pass
    if level == "fail":
        return {"busy": False, "level": "fail", "label": "Worker down",
                "items": [], "worker_level": level, "message": message}
    busy = bool(items)
    label = " · ".join(items) if items else "Worker idle"
    return {"busy": busy, "level": "busy" if busy else "ok", "label": label,
            "items": items, "worker_level": level, "message": message}


def system_info(*, conn: sqlite3.Connection | None = None) -> dict:
    """Small read-only facts for the /system page."""
    from ui import APP_VERSION

    with _conn(conn) as active:
        pending = active.execute(
            "SELECT COUNT(*) FROM commands WHERE status='pending'").fetchone()[0]
        running = active.execute(
            "SELECT COUNT(*) FROM commands WHERE status='running'").fetchone()[0]
    db_path = Path(config.ASSIGNMENTS_DB)
    db_bytes = db_path.stat().st_size if db_path.is_file() else 0
    try:
        usage = shutil.disk_usage(config.DATA_DIR)
        disk_free_pct = round(100 * usage.free / usage.total, 1) if usage.total else 0.0
        disk_free_bytes = usage.free
    except OSError:
        disk_free_pct, disk_free_bytes = 0.0, 0
    return {
        "version": APP_VERSION,
        "db_path": str(db_path),
        "db_bytes": db_bytes,
        "disk_free_bytes": disk_free_bytes,
        "disk_free_pct": disk_free_pct,
        "pending_commands": int(pending),
        "running_commands": int(running),
    }


def _parse(value: str | None) -> dt.datetime | None:
    if not value:
        return None
    try:
        return dt.datetime.strptime(value, config.UTC_FORMAT).replace(tzinfo=dt.timezone.utc)
    except (TypeError, ValueError):
        return None
