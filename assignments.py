"""SQLite-backed queue of scheduled rate-deck assignments.

Small on purpose: one table, short transactions, and WAL so the CLI and the scheduled worker can
touch the database at the same time without corrupting it.
"""
from __future__ import annotations

import datetime as dt
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import config

_INITIALIZED: set[tuple[str, int]] = set()
_INIT_LOCK = threading.Lock()


def _file_key(target: Path) -> tuple[str, int]:
    try:
        inode = target.stat().st_ino
    except OSError:
        inode = 0
    return str(target.resolve()), inode

PENDING = "pending"
RUNNING = "running"
DONE = "done"
FAILED = "failed"
CANCELLED = "cancelled"
_UTC_FORMAT = config.UTC_FORMAT

# Bumped whenever _migrate gains a step. Stored in PRAGMA user_version so a database is only
# touched when it is actually behind - see _migrate for why that matters.
SCHEMA_VERSION = 3

SCHEMA = """
CREATE TABLE IF NOT EXISTS assignments (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id           INTEGER,
    deck_id          INTEGER NOT NULL,
    deck_name        TEXT,
    trunk_id         INTEGER NOT NULL,
    trunk_name       TEXT,
    run_at           TEXT NOT NULL,
    previous_deck_id INTEGER,
    previous_captured INTEGER NOT NULL DEFAULT 0,
    rolled_back_at   TEXT,
    status           TEXT NOT NULL DEFAULT 'pending',
    attempts         INTEGER NOT NULL DEFAULT 0,
    last_error       TEXT,
    next_attempt_at  TEXT,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    UNIQUE(deck_id, trunk_id, run_at)
);
CREATE INDEX IF NOT EXISTS idx_assignments_due ON assignments(status, run_at);
CREATE INDEX IF NOT EXISTS idx_assignments_trunk ON assignments(status, trunk_id);
"""


def now_utc() -> str:
    """The current instant as the same ISO-8601 UTC text used for ``run_at``."""
    return dt.datetime.now(dt.timezone.utc).strftime(_UTC_FORMAT)


def add_minutes(now: str, minutes: int) -> str:
    """Add ``minutes`` to an ISO-8601 UTC instant, keeping the same format."""
    moment = dt.datetime.strptime(now, _UTC_FORMAT) + dt.timedelta(minutes=minutes)
    return moment.strftime(_UTC_FORMAT)


@contextmanager
def _session(conn: sqlite3.Connection | None = None):
    owned = conn is None
    active = conn or connect()
    try:
        yield active
    finally:
        if owned:
            active.close()


def connect(path: str | Path | None = None) -> sqlite3.Connection:
    """Open (and initialise) the queue database."""
    target = Path(path) if path is not None else Path(config.ASSIGNMENTS_DB)
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(target, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    key = _file_key(target)
    if key not in _INITIALIZED:
        with _INIT_LOCK:
            if key not in _INITIALIZED:
                mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
                if str(mode).lower() != "wal":
                    conn.execute("PRAGMA journal_mode=WAL")
                conn.executescript(SCHEMA)
                _migrate(conn)
                _INITIALIZED.add(key)
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    """Bring an older database up to the current schema (``PRAGMA user_version``).

    Returns immediately when the database is already current. That early return is load-bearing:
    writing ``user_version`` is a real transaction with an fsync, and ``connect()`` runs on every
    queue read - including every control-panel repaint. An unconditional write cost 75 ms per
    call against a 0.15 ms SELECT, so a migration that "changes" nothing still paid a disk sync
    on every keypress.

    ``previous_captured`` separates two states that look identical in ``previous_deck_id``:
    "the trunk had no deck" (captured, value ``NULL``) and "we never looked" (all rows written
    before this column existed). Rollback must tell them apart - one means clear the field,
    the other means we have nothing to restore.
    """
    current = conn.execute("PRAGMA user_version").fetchone()[0]
    if current >= SCHEMA_VERSION:
        return
    columns = {row[1] for row in conn.execute("PRAGMA table_info(assignments)")}
    if "next_attempt_at" not in columns:
        conn.execute("ALTER TABLE assignments ADD COLUMN next_attempt_at TEXT")
    if "previous_captured" not in columns:
        conn.execute("ALTER TABLE assignments ADD COLUMN previous_captured"
                     " INTEGER NOT NULL DEFAULT 0")
        # A row that already carries a previous_deck_id was captured by the old worker.
        conn.execute("UPDATE assignments SET previous_captured=1"
                     " WHERE previous_deck_id IS NOT NULL")
    if "rolled_back_at" not in columns:
        conn.execute("ALTER TABLE assignments ADD COLUMN rolled_back_at TEXT")
    if "job_id" not in columns:
        conn.execute("ALTER TABLE assignments ADD COLUMN job_id INTEGER")
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def schedule(
    *,
    deck_id: int,
    deck_name: str,
    trunk_id: int,
    trunk_name: str,
    run_at: str,
    job_id: int | None = None,
    previous_deck_id: int | None = None,
    created_at: str | None = None,
    check_active: bool = False,
    conn: sqlite3.Connection | None = None,
) -> int:
    """Insert a pending assignment; re-scheduling a failed/cancelled one resets it.

    ``check_active=True`` refuses a second pending/running job for the same deck and trunk. The
    check is inside the same transaction as the insert, so two schedulers cannot both win.
    """
    stamp = created_at or now_utc()
    with _session(conn) as active, active:
        if check_active:
            blocked = active.execute(
                "SELECT id, run_at FROM assignments"
                " WHERE deck_id=? AND trunk_id=? AND status IN (?, ?) AND run_at<>?"
                " ORDER BY run_at, id LIMIT 1",
                (deck_id, trunk_id, PENDING, RUNNING, run_at),
            ).fetchone()
            if blocked:
                raise ValueError(
                    f"deck {deck_id} is already queued for '{trunk_name}' at "
                    f"{blocked['run_at']} - cancel or reschedule that job first")
        active.execute(
            "INSERT INTO assignments"
            " (job_id, deck_id, deck_name, trunk_id, trunk_name, run_at, previous_deck_id,"
            "  status, attempts, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)"
            " ON CONFLICT(deck_id, trunk_id, run_at) DO NOTHING",
            (job_id, deck_id, deck_name, trunk_id, trunk_name, run_at, previous_deck_id,
             PENDING, stamp, stamp),
        )
        row = active.execute(
            "SELECT id, status FROM assignments WHERE deck_id=? AND trunk_id=? AND run_at=?",
            (deck_id, trunk_id, run_at),
        ).fetchone()
        if row["status"] in (FAILED, CANCELLED):
            active.execute(
                "UPDATE assignments SET status=?, attempts=0, last_error=NULL,"
                " next_attempt_at=NULL, job_id=COALESCE(?, job_id),"
                " previous_deck_id=COALESCE(?, previous_deck_id),"
                " updated_at=? WHERE id=?",
                (PENDING, job_id, previous_deck_id, stamp, row["id"]),
            )
        return int(row["id"])


def pending_for_trunk(trunk_id: int, *,
                      conn: sqlite3.Connection | None = None) -> list[dict[str, Any]]:
    """Every pending assignment on a trunk (soonest first)."""
    with _session(conn) as active:
        rows = active.execute(
            "SELECT * FROM assignments WHERE trunk_id=? AND status=? ORDER BY run_at, id",
            (trunk_id, PENDING)).fetchall()
        return [dict(row) for row in rows]


def schedule_job(
    *,
    job_id: int,
    deck_id: int,
    deck_name: str,
    trunk_id: int,
    trunk_name: str,
    run_at: str,
    replace: bool = False,
    previous_deck_id: int | None = None,
    now: str | None = None,
    conn: sqlite3.Connection | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    """Schedule a job's deck; returns ``(assignment_id, cancelled_rows)``.

    With ``replace=False`` another pending job on that trunk blocks the request, while this job's
    own pending schedule is replaced. With ``replace=True`` every pending row on the trunk is
    cancelled and the new pending row created in one transaction. A running assignment on the
    trunk always blocks replacement.
    """
    stamp = now or now_utc()
    with _session(conn) as active, active:
        active_rows = active.execute(
            "SELECT * FROM assignments WHERE trunk_id=? AND status IN (?, ?)"
            " ORDER BY run_at, id", (trunk_id, PENDING, RUNNING)).fetchall()
        if any(row["status"] == RUNNING for row in active_rows):
            raise ValueError(f"an assignment is already running on '{trunk_name}'")
        pending_rows = [dict(row) for row in active_rows if row["status"] == PENDING]
        own_pending = [row for row in pending_rows if row.get("job_id") == job_id]
        other_pending = [row for row in pending_rows if row.get("job_id") != job_id]
        if other_pending and not replace:
            first = other_pending[0]
            label = f"job #{first['job_id']}" if first.get("job_id") else (first["deck_name"] or "?")
            raise ValueError(
                f"a pending schedule already exists on '{trunk_name}' "
                f"({label} at {first['run_at']}) - tick Replace existing schedule")
        cancelled: list[dict[str, Any]] = []
        for row in (pending_rows if replace else own_pending):
            active.execute(
                "UPDATE assignments SET status=?, updated_at=? WHERE id=? AND status=?",
                (CANCELLED, stamp, row["id"], PENDING))
            cancelled.append(row)
        existing = active.execute(
            "SELECT * FROM assignments WHERE deck_id=? AND trunk_id=? AND run_at=?",
            (deck_id, trunk_id, run_at)).fetchone()
        if existing is not None and existing["status"] == DONE:
            raise ValueError("an assignment for this deck at that time already ran")
        if existing is not None:
            active.execute(
                "UPDATE assignments SET job_id=?, deck_name=?, trunk_name=?, status=?,"
                " attempts=0, last_error=NULL, next_attempt_at=NULL, previous_deck_id=?,"
                " updated_at=? WHERE id=?",
                (job_id, deck_name, trunk_name, PENDING, previous_deck_id, stamp,
                 existing["id"]))
            return int(existing["id"]), cancelled
        cur = active.execute(
            "INSERT INTO assignments"
            " (job_id, deck_id, deck_name, trunk_id, trunk_name, run_at, previous_deck_id,"
            "  status, attempts, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)",
            (job_id, deck_id, deck_name, trunk_id, trunk_name, run_at, previous_deck_id,
             PENDING, stamp, stamp))
        return int(cur.lastrowid), cancelled


def active_for(deck_id: int, trunk_id: int, *, conn: sqlite3.Connection | None = None
               ) -> dict[str, Any] | None:
    """The pending/running job for this deck and trunk, if one exists."""
    with _session(conn) as active:
        row = active.execute(
            "SELECT * FROM assignments"
            " WHERE deck_id=? AND trunk_id=? AND status IN (?, ?)"
            " ORDER BY run_at, id LIMIT 1",
            (deck_id, trunk_id, PENDING, RUNNING),
        ).fetchone()
        return dict(row) if row else None


def list_all(
    *,
    status: str | None = None,
    conn: sqlite3.Connection | None = None,
) -> list[dict[str, Any]]:
    """Every assignment, soonest first, optionally filtered by status."""
    with _session(conn) as active:
        if status is not None:
            rows = active.execute(
                "SELECT * FROM assignments WHERE status=? ORDER BY run_at, id",
                (status,),
            ).fetchall()
        else:
            rows = active.execute("SELECT * FROM assignments ORDER BY run_at, id").fetchall()
        return [dict(row) for row in rows]


def cancel(job_id: int, *, conn: sqlite3.Connection | None = None,
           now: str | None = None) -> bool:
    """Cancel a pending or failed assignment.

    False when it is missing, already finished, or currently running. A running job may already
    have PATCHed the trunk; marking it cancelled would hide that, and the worker's later
    ``finish(DONE)`` would overwrite the cancellation anyway.
    """
    stamp = now or now_utc()
    with _session(conn) as active, active:
        cur = active.execute(
            "UPDATE assignments SET status=?, next_attempt_at=NULL, updated_at=?"
            " WHERE id=? AND status IN (?, ?)",
            (CANCELLED, stamp, job_id, PENDING, FAILED),
        )
        return cur.rowcount == 1


def reschedule(job_id: int, run_at: str, *, conn: sqlite3.Connection | None = None,
               now: str | None = None) -> bool:
    """Move a pending job to a new instant; false when it is missing or already started.

    ``run_at`` must be the queue's UTC format. A collision with another job for the same deck and
    trunk is reported as a ``ValueError`` rather than letting ``sqlite3.IntegrityError`` escape -
    ``UNIQUE(deck_id, trunk_id, run_at)`` is the reason, and the caller should not have to know.
    """
    stamp = now or now_utc()
    try:
        with _session(conn) as active, active:
            cur = active.execute(
                "UPDATE assignments SET run_at=?, next_attempt_at=NULL, updated_at=?"
                " WHERE id=? AND status=?",
                (run_at, stamp, job_id, PENDING),
            )
            return cur.rowcount == 1
    except sqlite3.IntegrityError as exc:
        raise ValueError(
            "another job for this deck and trunk is already scheduled at that time") from exc


def lateness_seconds(run_at: str, now: str) -> int | None:
    """How late ``run_at`` is at ``now`` (seconds); ``None`` when either timestamp is malformed."""
    try:
        due_at = dt.datetime.strptime(run_at, _UTC_FORMAT)
        moment = dt.datetime.strptime(now, _UTC_FORMAT)
    except (TypeError, ValueError):
        return None
    return int((moment - due_at).total_seconds())


def due(now: str, *, conn: sqlite3.Connection | None = None) -> list[dict[str, Any]]:
    """Pending assignments whose run time (or retry time) has arrived."""
    with _session(conn) as active:
        rows = active.execute(
            "SELECT * FROM assignments"
            " WHERE status=? AND COALESCE(next_attempt_at, run_at)<=?"
            " ORDER BY run_at, id",
            (PENDING, now),
        ).fetchall()
        return [dict(row) for row in rows]


def reclaim_stale(
    now: str,
    *,
    stale_after_minutes: int = 30,
    conn: sqlite3.Connection,
) -> int:
    """Recover abandoned ``running`` jobs so a crashed worker does not wedge the queue."""
    cutoff = (
        dt.datetime.strptime(now, _UTC_FORMAT) - dt.timedelta(minutes=stale_after_minutes)
    ).strftime(_UTC_FORMAT)
    reason = "worker timed out or crashed while running"
    with conn:
        retried = conn.execute(
            "UPDATE assignments SET status=?, last_error=COALESCE(last_error, ?),"
            " next_attempt_at=?, updated_at=?"
            " WHERE status=? AND updated_at<=? AND attempts<?",
            (PENDING, reason, now, now, RUNNING, cutoff, config.ASSIGN_MAX_ATTEMPTS),
        ).rowcount
        failed = conn.execute(
            "UPDATE assignments SET status=?, last_error=COALESCE(last_error, ?),"
            " next_attempt_at=NULL, updated_at=?"
            " WHERE status=? AND updated_at<=? AND attempts>=?",
            (FAILED, reason, now, RUNNING, cutoff, config.ASSIGN_MAX_ATTEMPTS),
        ).rowcount
        return int(retried) + int(failed)


def set_previous_deck(job_id: int, previous_deck_id: int | None, *,
                      conn: sqlite3.Connection, now: str | None = None,
                      attempts: int | None = None) -> bool:
    """Record the trunk's real prior deck at assignment time, for rollback.

    ``previous_captured=1`` is what makes a ``NULL`` meaningful: it means the trunk genuinely
    had no deck, so a rollback should clear the field rather than shrug. When ``attempts`` is
    supplied, only this running attempt may write it.
    """
    stamp = now or now_utc()
    with conn:
        if attempts is None:
            cur = conn.execute(
                "UPDATE assignments SET previous_deck_id=?, previous_captured=1, updated_at=?"
                " WHERE id=?",
                (previous_deck_id, stamp, job_id),
            )
        else:
            cur = conn.execute(
                "UPDATE assignments SET previous_deck_id=?, previous_captured=1, updated_at=?"
                " WHERE id=? AND status=? AND attempts=?",
                (previous_deck_id, stamp, job_id, RUNNING, attempts),
            )
        return cur.rowcount == 1


def mark_rolled_back(job_id: int, *, conn: sqlite3.Connection,
                     now: str | None = None) -> bool:
    """Stamp a job as reversed; false when another process already stamped it."""
    stamp = now or now_utc()
    with conn:
        cur = conn.execute(
            "UPDATE assignments SET rolled_back_at=?, updated_at=?"
            " WHERE id=? AND rolled_back_at IS NULL",
            (stamp, stamp, job_id),
        )
        return cur.rowcount == 1


def claim(job_id: int, now: str, *, conn: sqlite3.Connection,
          trunk_id: int | None = None) -> bool:
    """Atomically take a pending job; false when another process already took it.

    When ``trunk_id`` is supplied, also refuse if another job for the same trunk is already
    running. The claim and the check are one UPDATE, so two processes cannot both win.
    """
    with conn:
        if trunk_id is None:
            cur = conn.execute(
                "UPDATE assignments SET status=?, attempts=attempts+1, updated_at=?"
                " WHERE id=? AND status=?",
                (RUNNING, now, job_id, PENDING),
            )
        else:
            cur = conn.execute(
                "UPDATE assignments SET status=?, attempts=attempts+1, updated_at=?"
                " WHERE id=? AND status=?"
                " AND NOT EXISTS ("
                "   SELECT 1 FROM assignments AS other"
                "   WHERE other.trunk_id=? AND other.status=? AND other.id<>?"
                " )",
                (RUNNING, now, job_id, PENDING, trunk_id, RUNNING, job_id),
            )
        return cur.rowcount == 1


def still_claimed(job_id: int, attempts: int, *, conn: sqlite3.Connection) -> bool:
    """True while this exact running attempt still owns the job."""
    row = conn.execute(
        "SELECT 1 FROM assignments WHERE id=? AND status=? AND attempts=?",
        (job_id, RUNNING, attempts),
    ).fetchone()
    return row is not None


def finish(
    job_id: int,
    status: str,
    *,
    error: str | None = None,
    conn: sqlite3.Connection,
    now: str | None = None,
    next_attempt_at: str | None = None,
    attempts: int | None = None,
) -> bool:
    """Move a job to a terminal (or retry) state; ``next_attempt_at`` delays a retry.

    When ``attempts`` is supplied, the update only applies if the row is still the same running
    attempt. That stops a slow worker from overwriting a job another worker reclaimed and ran.
    """
    stamp = now or now_utc()
    with conn:
        if attempts is None:
            cur = conn.execute(
                "UPDATE assignments SET status=?, last_error=?, next_attempt_at=?,"
                " updated_at=? WHERE id=?",
                (status, error, next_attempt_at, stamp, job_id),
            )
        else:
            cur = conn.execute(
                "UPDATE assignments SET status=?, last_error=?, next_attempt_at=?,"
                " updated_at=? WHERE id=? AND status=? AND attempts=?",
                (status, error, next_attempt_at, stamp, job_id, RUNNING, attempts),
            )
        return cur.rowcount == 1


def get(job_id: int, *, conn: sqlite3.Connection | None = None) -> dict[str, Any] | None:
    with _session(conn) as active:
        row = active.execute("SELECT * FROM assignments WHERE id=?", (job_id,)).fetchone()
        return dict(row) if row else None
