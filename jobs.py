"""The dashboard job state machine and its persistence (DASHBOARD_PLAN §5 / PROJECT_PLAN §5).

Every status change goes through ``transition``: the allowed edges live in one table, and each
change appends a ``job_events`` row so the audit trail is never an afterthought.
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager

import db

STATUSES = (
    "received", "needs_input", "ready_for_review", "approved", "uploaded", "scheduled",
    "active", "failed", "rolled_back",
)

ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "received": frozenset({"needs_input", "ready_for_review", "failed"}),
    "needs_input": frozenset({"received", "failed"}),
    "ready_for_review": frozenset({"needs_input", "approved", "failed"}),
    "approved": frozenset({"needs_input", "uploaded", "failed"}),
    "uploaded": frozenset({"scheduled", "failed"}),
    "scheduled": frozenset({"active", "uploaded", "failed"}),
    "active": frozenset({"rolled_back"}),
    "failed": frozenset({"received", "needs_input", "ready_for_review", "approved",
                         "uploaded", "scheduled"}),
    "rolled_back": frozenset(),
}


class JobTransitionError(ValueError):
    """A status change the state machine does not allow."""


@contextmanager
def _conn(conn: sqlite3.Connection | None):
    owned = conn is None
    active = conn or db.connect()
    try:
        yield active
    finally:
        if owned:
            active.close()


def create_job(
    *,
    status: str = "received",
    source: str = "upload",
    carrier_id: int | None = None,
    trunk_id: int | None = None,
    effective_date: str | None = None,
    extracted: dict | None = None,
    actor: str = "system",
    conn: sqlite3.Connection | None = None,
) -> int:
    """Insert a job (default ``received``) and its creation event; return the new id."""
    if status not in STATUSES:
        raise JobTransitionError(f"unknown job status: {status!r}")
    stamp = db.now_utc()
    with _conn(conn) as active, active:
        cur = active.execute(
            "INSERT INTO jobs (status, source, carrier_id, trunk_id, effective_date,"
            " extracted_json, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (status, source, carrier_id, trunk_id, effective_date,
             json.dumps(extracted) if extracted is not None else None, stamp, stamp),
        )
        job_id = int(cur.lastrowid)
        active.execute(
            "INSERT INTO job_events (job_id, ts, from_status, to_status, action, actor)"
            " VALUES (?, ?, NULL, ?, 'created', ?)",
            (job_id, stamp, status, actor),
        )
        return job_id


def get_job(job_id: int, *, conn: sqlite3.Connection | None = None) -> dict | None:
    with _conn(conn) as active:
        row = active.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return dict(row) if row else None


def list_jobs(*, status: str | None = None,
              conn: sqlite3.Connection | None = None) -> list[dict]:
    with _conn(conn) as active:
        if status is None:
            rows = active.execute("SELECT * FROM jobs ORDER BY id").fetchall()
        else:
            rows = active.execute("SELECT * FROM jobs WHERE status=? ORDER BY id",
                                  (status,)).fetchall()
        return [dict(row) for row in rows]


def transition(
    job_id: int,
    to_status: str,
    *,
    action: str,
    actor: str = "system",
    details: dict | None = None,
    failure_reason: str | None = None,
    conn: sqlite3.Connection | None = None,
) -> dict:
    """Move a job to ``to_status`` atomically, or raise ``JobTransitionError``.

    A failed transition leaves the database untouched: the status check, update and audit append
    happen in one transaction.
    """
    if to_status not in STATUSES:
        raise JobTransitionError(f"unknown job status: {to_status!r}")
    stamp = db.now_utc()
    with _conn(conn) as active, active:
        row = active.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise LookupError(f"job {job_id} not found")
        current = row["status"]
        if to_status not in ALLOWED_TRANSITIONS.get(current, frozenset()):
            raise JobTransitionError(
                f"job {job_id}: cannot move from {current} to {to_status}")
        reason = (failure_reason if to_status == "failed"
                  else None)
        active.execute(
            "UPDATE jobs SET status=?, failure_reason=?, updated_at=? WHERE id=?",
            (to_status, reason, stamp, job_id),
        )
        active.execute(
            "INSERT INTO job_events"
            " (job_id, ts, from_status, to_status, action, actor, details_json)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (job_id, stamp, current, to_status, action, actor,
             json.dumps(details) if details is not None else None),
        )
        updated = active.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return dict(updated)


def add_file(
    job_id: int,
    *,
    role: str,
    path: str,
    sha256: str,
    size_bytes: int,
    original_name: str | None = None,
    conn: sqlite3.Connection | None = None,
) -> int:
    stamp = db.now_utc()
    with _conn(conn) as active, active:
        cur = active.execute(
            "INSERT INTO job_files"
            " (job_id, role, original_name, path, sha256, size_bytes, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (job_id, role, original_name, str(path), sha256, int(size_bytes), stamp),
        )
        return int(cur.lastrowid)


def list_files(job_id: int, *, conn: sqlite3.Connection | None = None) -> list[dict]:
    with _conn(conn) as active:
        rows = active.execute(
            "SELECT * FROM job_files WHERE job_id=? ORDER BY id", (job_id,)).fetchall()
        return [dict(row) for row in rows]


def events_for(job_id: int, *, conn: sqlite3.Connection | None = None) -> list[dict]:
    with _conn(conn) as active:
        rows = active.execute(
            "SELECT * FROM job_events WHERE job_id=? ORDER BY id", (job_id,)).fetchall()
        return [dict(row) for row in rows]


_ATTENTION_ORDER = (
    "CASE j.status"
    " WHEN 'needs_input' THEN 0 WHEN 'failed' THEN 0"
    " WHEN 'ready_for_review' THEN 1"
    " WHEN 'scheduled' THEN 2 WHEN 'uploaded' THEN 2"
    " ELSE 3 END"
)


def queue_jobs(*, statuses=None, trunk_id=None, q=None, page: int = 1,
               page_size: int = 100,
               conn: sqlite3.Connection | None = None) -> tuple[list[dict], int]:
    """Filtered, attention-ordered, paginated queue rows; returns ``(rows, total)``."""
    statuses = [s for s in (statuses or []) if s in STATUSES]
    page = max(1, int(page or 1))
    page_size = min(500, max(1, int(page_size or 100)))
    clauses: list[str] = []
    params: list = []
    if statuses:
        clauses.append("j.status IN (" + ",".join("?" * len(statuses)) + ")")
        params.extend(statuses)
    if trunk_id is not None:
        clauses.append("j.trunk_id = ?")
        params.append(int(trunk_id))
    text = str(q or "").strip()
    if text:
        like = f"%{text}%"
        clauses.append(
            "(CAST(j.id AS TEXT) LIKE ? OR COALESCE(j.requested_deck_name,'') LIKE ?"
            " OR COALESCE(t.name,'') LIKE ? OR COALESCE(c.name,'') LIKE ?"
            " OR EXISTS (SELECT 1 FROM job_files jf WHERE jf.job_id = j.id"
            "            AND COALESCE(jf.original_name,'') LIKE ?))")
        params.extend([like] * 5)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    base_from = (" FROM jobs j"
                 " LEFT JOIN trunks t ON t.id = j.trunk_id"
                 " LEFT JOIN carriers c ON c.id = t.carrier_id")
    with _conn(conn) as active:
        total = int(active.execute(
            "SELECT COUNT(*)" + base_from + where, params).fetchone()[0])
        rows = active.execute(
            "SELECT j.*, t.name AS trunk_name, c.name AS carrier_name,"
            " (SELECT COUNT(*) FROM job_files jf WHERE jf.job_id = j.id) AS file_count"
            + base_from + where
            + f" ORDER BY {_ATTENTION_ORDER}, j.id DESC LIMIT ? OFFSET ?",
            [*params, page_size, (page - 1) * page_size]).fetchall()
        return [dict(row) for row in rows], total
