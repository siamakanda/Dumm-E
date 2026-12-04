"""SQLite-backed queue of scheduled rate-deck assignments.

Small on purpose: one table, short transactions, and WAL so the CLI and the scheduled worker can
touch the database at the same time without corrupting it.
"""
from __future__ import annotations

import datetime as dt
import sqlite3
from pathlib import Path
from typing import Any

import config

PENDING = "pending"
RUNNING = "running"
DONE = "done"
FAILED = "failed"
CANCELLED = "cancelled"

SCHEMA = """
CREATE TABLE IF NOT EXISTS assignments (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    deck_id          INTEGER NOT NULL,
    deck_name        TEXT,
    trunk_id         INTEGER NOT NULL,
    trunk_name       TEXT,
    run_at           TEXT NOT NULL,
    previous_deck_id INTEGER,
    status           TEXT NOT NULL DEFAULT 'pending',
    attempts         INTEGER NOT NULL DEFAULT 0,
    last_error       TEXT,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    UNIQUE(deck_id, trunk_id, run_at)
);
CREATE INDEX IF NOT EXISTS idx_assignments_due ON assignments(status, run_at);
"""


def now_utc() -> str:
    """The current instant as the same ISO-8601 UTC text used for ``run_at``."""
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def connect(path: str | Path | None = None) -> sqlite3.Connection:
    """Open (and initialise) the queue database."""
    target = Path(path) if path is not None else Path(config.ASSIGNMENTS_DB)
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(target, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.executescript(SCHEMA)
    return conn


def schedule(
    *,
    deck_id: int,
    deck_name: str,
    trunk_id: int,
    trunk_name: str,
    run_at: str,
    previous_deck_id: int | None = None,
    created_at: str | None = None,
    conn: sqlite3.Connection | None = None,
) -> int:
    """Insert a pending assignment; the same deck/trunk/run_at is a no-op that returns its id."""
    owned = conn is None
    conn = conn or connect()
    stamp = created_at or now_utc()
    try:
        with conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO assignments"
                " (deck_id, deck_name, trunk_id, trunk_name, run_at, previous_deck_id,"
                "  status, attempts, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?)",
                (deck_id, deck_name, trunk_id, trunk_name, run_at, previous_deck_id,
                 PENDING, stamp, stamp),
            )
            if cur.rowcount:
                return int(cur.lastrowid)
            row = conn.execute(
                "SELECT id FROM assignments WHERE deck_id=? AND trunk_id=? AND run_at=?",
                (deck_id, trunk_id, run_at),
            ).fetchone()
            return int(row["id"])
    finally:
        if owned:
            conn.close()


def due(now: str, *, conn: sqlite3.Connection | None = None) -> list[dict[str, Any]]:
    """Pending assignments whose ``run_at`` is at or before ``now``."""
    owned = conn is None
    conn = conn or connect()
    try:
        rows = conn.execute(
            "SELECT * FROM assignments WHERE status=? AND run_at<=? ORDER BY run_at, id",
            (PENDING, now),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        if owned:
            conn.close()


def claim(job_id: int, now: str, *, conn: sqlite3.Connection) -> bool:
    """Atomically take a pending job; false when another process already took it."""
    with conn:
        cur = conn.execute(
            "UPDATE assignments SET status=?, attempts=attempts+1, updated_at=?"
            " WHERE id=? AND status=?",
            (RUNNING, now, job_id, PENDING),
        )
        return cur.rowcount == 1


def finish(
    job_id: int,
    status: str,
    *,
    error: str | None = None,
    conn: sqlite3.Connection,
    now: str | None = None,
) -> None:
    """Move a job to a terminal (or retry) state."""
    stamp = now or now_utc()
    with conn:
        conn.execute(
            "UPDATE assignments SET status=?, last_error=?, updated_at=? WHERE id=?",
            (status, error, stamp, job_id),
        )


def get(job_id: int, *, conn: sqlite3.Connection | None = None) -> dict[str, Any] | None:
    owned = conn is None
    conn = conn or connect()
    try:
        row = conn.execute("SELECT * FROM assignments WHERE id=?", (job_id,)).fetchone()
        return dict(row) if row else None
    finally:
        if owned:
            conn.close()
