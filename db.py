"""SQLite store for dashboard jobs/commands (DASHBOARD_PLAN).

Shares ``data/dumm_e.db`` with ``assignments.py``. That module tracks its own schema with
``PRAGMA user_version``; this module keeps a numbered ``schema_migrations`` table instead so the
two migrations never fight over the single per-file version integer.
"""
from __future__ import annotations

import datetime as dt
import sqlite3
import threading
from pathlib import Path

import config

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
_INITIALIZED: set[tuple[str, int]] = set()
_INIT_LOCK = threading.Lock()


def _file_key(target: Path) -> tuple[str, int]:
    try:
        inode = target.stat().st_ino
    except OSError:
        inode = 0
    return str(target.resolve()), inode


def now_utc() -> str:
    """The one timestamp format the store writes: ISO-8601 UTC, second precision, trailing Z."""
    return dt.datetime.now(dt.timezone.utc).strftime(config.UTC_FORMAT)


def connect(path: str | Path | None = None) -> sqlite3.Connection:
    """Open the store and bring its schema up to date."""
    target = Path(path) if path is not None else Path(config.ASSIGNMENTS_DB)
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(target, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")
    key = _file_key(target)
    if key not in _INITIALIZED:
        with _INIT_LOCK:
            if key not in _INITIALIZED:
                mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
                if str(mode).lower() != "wal":
                    conn.execute("PRAGMA journal_mode=WAL")
                migrate(conn)
                _INITIALIZED.add(key)
    return conn


def migrate(conn: sqlite3.Connection) -> None:
    """Apply every numbered ``migrations/*.sql`` not yet recorded, once, in order."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        " version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)")
    applied = {row[0] for row in conn.execute("SELECT version FROM schema_migrations")}
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        version = _version_of(path)
        if version is None or version in applied:
            continue
        sql = path.read_text(encoding="utf-8")
        conn.executescript(sql)
        conn.execute("INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                     (version, now_utc()))
        conn.commit()
        applied.add(version)


def _version_of(path: Path) -> int | None:
    head = path.name.split("_", 1)[0]
    return int(head) if head.isdigit() else None


def alive(conn: sqlite3.Connection) -> bool:
    """A cheap read for health/system pages: does the database answer?"""
    try:
        conn.execute("SELECT 1").fetchone()
        return True
    except sqlite3.Error:
        return False
