"""The worker command queue (DASHBOARD_PLAN §2.2).

The web process only ever writes DB state; a command row is how it asks the worker to do a
portal operation (``sync_trunks``, ``rollback``, later ``retry_job``).
"""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
from contextlib import contextmanager

import config
import db

PENDING = "pending"
RUNNING = "running"
DONE = "done"
FAILED = "failed"
_FINISHED = (DONE, FAILED)


@contextmanager
def _conn(conn: sqlite3.Connection | None):
    owned = conn is None
    active = conn or db.connect()
    try:
        yield active
    finally:
        if owned:
            active.close()


def enqueue(
    kind: str,
    *,
    job_id: int | None = None,
    payload: dict | None = None,
    requested_by: str = "system",
    conn: sqlite3.Connection | None = None,
    now: str | None = None,
) -> int:
    stamp = now or db.now_utc()
    with _conn(conn) as active, active:
        cur = active.execute(
            "INSERT INTO commands"
            " (kind, job_id, payload_json, status, requested_by, requested_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (kind, job_id, json.dumps(payload) if payload is not None else None,
             PENDING, requested_by, stamp),
        )
        return int(cur.lastrowid)


def get(cmd_id: int, *, conn: sqlite3.Connection | None = None) -> dict | None:
    with _conn(conn) as active:
        row = active.execute("SELECT * FROM commands WHERE id=?", (cmd_id,)).fetchone()
        return dict(row) if row else None


def list_all(*, status: str | None = None,
             conn: sqlite3.Connection | None = None) -> list[dict]:
    with _conn(conn) as active:
        if status is None:
            rows = active.execute("SELECT * FROM commands ORDER BY id").fetchall()
        else:
            rows = active.execute("SELECT * FROM commands WHERE status=? ORDER BY id",
                                  (status,)).fetchall()
        return [dict(row) for row in rows]


def active_for_job(job_id: int, *, kind: str | None = None,
                   conn: sqlite3.Connection | None = None) -> list[dict]:
    with _conn(conn) as active:
        if kind is None:
            rows = active.execute(
                "SELECT * FROM commands WHERE job_id=? AND status IN (?, ?) ORDER BY id",
                (job_id, PENDING, RUNNING)).fetchall()
        else:
            rows = active.execute(
                "SELECT * FROM commands WHERE job_id=? AND kind=?"
                " AND status IN (?, ?) ORDER BY id",
                (job_id, kind, PENDING, RUNNING)).fetchall()
        return [dict(row) for row in rows]


def claim_next(now: str | None = None, *,
               conn: sqlite3.Connection | None = None) -> dict | None:
    """Atomically take the oldest pending command, or return ``None``."""
    stamp = now or db.now_utc()
    with _conn(conn) as active, active:
        row = active.execute(
            "SELECT id FROM commands WHERE status=? ORDER BY id LIMIT 1",
            (PENDING,),
        ).fetchone()
        if row is None:
            return None
        cur = active.execute(
            "UPDATE commands SET status=?, started_at=? WHERE id=? AND status=?",
            (RUNNING, stamp, row["id"], PENDING),
        )
        if cur.rowcount != 1:
            return None
        claimed = active.execute("SELECT * FROM commands WHERE id=?", (row["id"],)).fetchone()
        return dict(claimed)


def finish(
    cmd_id: int,
    status: str,
    *,
    result: dict | None = None,
    conn: sqlite3.Connection | None = None,
    now: str | None = None,
) -> bool:
    """Move a command to ``done`` or ``failed`` with its JSON result."""
    if status not in _FINISHED:
        raise ValueError(f"finish status must be done or failed (got {status!r})")
    stamp = now or db.now_utc()
    with _conn(conn) as active, active:
        cur = active.execute(
            "UPDATE commands SET status=?, finished_at=?, result_json=? WHERE id=?",
            (status, stamp, json.dumps(result) if result is not None else None, cmd_id),
        )
        return cur.rowcount == 1


def reclaim_stale(
    now: str,
    *,
    stale_after_minutes: int = 30,
    conn: sqlite3.Connection | None = None,
) -> int:
    """Return abandoned ``running`` commands (a crashed worker) to ``pending``."""
    cutoff = (
        dt.datetime.strptime(now, config.UTC_FORMAT)
        - dt.timedelta(minutes=stale_after_minutes)
    ).strftime(config.UTC_FORMAT)
    with _conn(conn) as active, active:
        cur = active.execute(
            "UPDATE commands SET status=?, started_at=NULL"
            " WHERE status=? AND started_at IS NOT NULL AND started_at<=?",
            (PENDING, RUNNING, cutoff),
        )
        return int(cur.rowcount)
