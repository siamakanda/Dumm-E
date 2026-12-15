"""Worker heartbeat and system facts for the dashboard (DASHBOARD_PLAN §7.1, §7.12)."""
from __future__ import annotations

import datetime as dt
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
