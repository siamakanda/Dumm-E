"""The dashboard job state machine and its persistence (DASHBOARD_PLAN §5 / PROJECT_PLAN §5).

Every status change goes through ``transition``: the allowed edges live in one table, and each
change appends a ``job_events`` row so the audit trail is never an afterthought.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

import config
import db

STATUSES = (
    "draft", "received", "needs_input", "ready_for_review", "approved", "uploaded",
    "scheduled", "active", "failed", "rolled_back",
)

# Delete is a local cleanup only (never touches the switch deck). It is allowed for safe states
# where no worker action is in flight and no switch deck/assignment depends on the row.
DELETABLE_STATUSES = frozenset({"draft", "needs_input", "ready_for_review", "failed",
                                "rolled_back"})
# Discard also removes the uploaded (not activated) switch deck through a worker command.
DISCARDABLE_STATUSES = frozenset({"uploaded", "scheduled"})

ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "draft": frozenset({"received", "failed"}),
    "received": frozenset({"needs_input", "ready_for_review", "failed"}),
    "needs_input": frozenset({"received", "failed"}),
    "ready_for_review": frozenset({"needs_input", "approved", "failed", "received"}),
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
    effective_date_source: str | None = None,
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
            " effective_date_source, extracted_json, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (status, source, carrier_id, trunk_id, effective_date,
             effective_date_source,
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


def inputs_hash(job: dict, files: list[dict]) -> str:
    """Stable digest of the operator/source inputs that affect conversion."""
    payload = {
        "trunk_id": job.get("trunk_id"),
        "effective_date": job.get("effective_date") or "",
        "billing_cycle": job.get("billing_cycle") or "",
        "column_map_json": job.get("column_map_json") or "",
        "transforms_json": job.get("transforms_json") or "",
        "merge_files": int(job.get("merge_files") or 0),
        "files": sorted(str(item.get("sha256") or "")
                        for item in files if item.get("role") == "original"),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def reprocess_needed(job: dict, files: list[dict]) -> bool:
    """True when a processed job's saved inputs differ from what was processed."""
    if job.get("status") != "ready_for_review":
        return False
    stored = job.get("processed_inputs_hash")
    if not stored:
        return bool(job.get("converted_row_count"))
    return stored != inputs_hash(job, files)


def list_jobs(*, status: str | None = None,
              conn: sqlite3.Connection | None = None) -> list[dict]:
    with _conn(conn) as active:
        if status is None:
            rows = active.execute("SELECT * FROM jobs ORDER BY id").fetchall()
        else:
            rows = active.execute("SELECT * FROM jobs WHERE status=? ORDER BY id",
                                  (status,)).fetchall()
        return [dict(row) for row in rows]


def status_counts(*, conn: sqlite3.Connection | None = None,
                  include_archived: bool = False) -> dict[str, int]:
    """Return a mapping of every known status to its job count (zero-filled)."""
    counts = {status: 0 for status in STATUSES}
    with _conn(conn) as active:
        where = "" if include_archived else " WHERE archived_at IS NULL"
        rows = active.execute(
            "SELECT status, COUNT(*) AS n FROM jobs" + where + " GROUP BY status").fetchall()
    for row in rows:
        status = row["status"]
        if status in counts:
            counts[status] = int(row["n"] or 0)
    return counts


def transition(
    job_id: int,
    to_status: str,
    *,
    action: str,
    actor: str = "system",
    details: dict | None = None,
    failure_reason: str | None = None,
    failure_stage: str | None = None,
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
        if to_status in ("failed", "needs_input"):
            reason = failure_reason if failure_reason is not None else row["failure_reason"]
            stage = failure_stage if failure_stage is not None else row["failure_stage"]
        else:
            reason = None
            stage = None
        active.execute(
            "UPDATE jobs SET status=?, failure_reason=?, failure_stage=?, updated_at=?"
            " WHERE id=?",
            (to_status, reason, stage, stamp, job_id),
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


def delete_job_rows(job_id: int, *,
                    conn: sqlite3.Connection | None = None) -> list[dict]:
    """Delete a job and its dependent rows; return its attached job_files rows for cleanup.

    Commands that referenced the job are detached (``job_id=NULL``) so worker command history
    survives; the caller removes unreferenced archive files and writes the admin audit entry.
    """
    with _conn(conn) as active, active:
        files = [dict(row) for row in active.execute(
            "SELECT * FROM job_files WHERE job_id=?", (job_id,)).fetchall()]
        active.execute("DELETE FROM job_validation_findings WHERE job_id=?", (job_id,))
        active.execute("DELETE FROM job_diff_rows WHERE job_id=?", (job_id,))
        active.execute("DELETE FROM job_diff_summary WHERE job_id=?", (job_id,))
        active.execute("DELETE FROM job_files WHERE job_id=?", (job_id,))
        active.execute("DELETE FROM job_events WHERE job_id=?", (job_id,))
        active.execute("UPDATE commands SET job_id=NULL WHERE job_id=?", (job_id,))
        active.execute("DELETE FROM settings WHERE key IN (?, ?, ?)",
                       (f"job_progress:{job_id}", f"diff_progress:{job_id}",
                        f"{_DIFF_DETAIL_PRUNED_PREFIX}{job_id}"))
        active.execute("DELETE FROM jobs WHERE id=?", (job_id,))
        return files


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


_MUTABLE_FIELDS = {
    "trunk_id", "effective_date", "effective_date_source", "billing_cycle",
    "billing_cycle_confirmed", "extracted_json", "deck_type", "requested_deck_name",
    "switch_deck_id",
    "previous_deck_id", "converted_row_count", "approved_by", "approved_at",
    "ai_used", "failure_reason", "failure_stage", "column_map_json", "transforms_json",
    "processed_inputs_hash", "merge_files", "activate_now", "planned_run_at",
    "activation_mode", "activation_replace", "archived_at",
}


def update_job_fields(job_id: int, *, conn: sqlite3.Connection | None = None,
                      **fields) -> dict:
    """Update whitelisted job columns (not the status; use ``transition`` for that)."""
    updates = {key: value for key, value in fields.items() if key in _MUTABLE_FIELDS}
    if "extracted_json" in updates and not isinstance(
            updates["extracted_json"], (str, type(None))):
        updates["extracted_json"] = json.dumps(updates["extracted_json"])
    updates["updated_at"] = db.now_utc()
    columns = ", ".join(f"{name}=?" for name in updates)
    with _conn(conn) as active, active:
        cur = active.execute(f"UPDATE jobs SET {columns} WHERE id=?",
                             [*updates.values(), job_id])
        if cur.rowcount == 0:
            raise LookupError(f"job {job_id} not found")
        row = active.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return dict(row)


def log_event(job_id: int, action: str, *, actor: str = "system",
              details: dict | None = None, from_status: str | None = None,
              to_status: str | None = None,
              conn: sqlite3.Connection | None = None) -> int:
    """Append an audit row without changing the job status."""
    with _conn(conn) as active, active:
        cur = active.execute(
            "INSERT INTO job_events"
            " (job_id, ts, from_status, to_status, action, actor, details_json)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (job_id, db.now_utc(), from_status, to_status, action, actor,
             json.dumps(details) if details is not None else None),
        )
        return int(cur.lastrowid)


def replace_findings(job_id: int, findings: list[dict], *,
                     conn: sqlite3.Connection | None = None) -> None:
    """Replace every validation finding for a job (used on each reprocess)."""
    with _conn(conn) as active, active:
        active.execute("DELETE FROM job_validation_findings WHERE job_id=?", (job_id,))
        for finding in findings:
            active.execute(
                "INSERT INTO job_validation_findings"
                " (job_id, file_id, severity, code, message, row_refs_json)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (job_id, finding.get("file_id"), finding["severity"], finding["code"],
                 finding["message"], json.dumps(finding.get("rows") or [])),
            )


def mark_warnings_acknowledged(job_id: int, finding_ids, *, actor: str,
                               now: str | None = None,
                               conn: sqlite3.Connection | None = None) -> int:
    """Stamp acknowledged_by/at on the listed warning findings of a job."""
    ids = [int(value) for value in (finding_ids or [])]
    if not ids:
        return 0
    stamp = now or db.now_utc()
    placeholders = ",".join("?" * len(ids))
    with _conn(conn) as active, active:
        cur = active.execute(
            f"UPDATE job_validation_findings SET acknowledged_by=?, acknowledged_at=?"
            f" WHERE job_id=? AND severity='warn' AND id IN ({placeholders})",
            [actor, stamp, job_id, *ids])
        return int(cur.rowcount)


def list_findings(job_id: int, *,
                  conn: sqlite3.Connection | None = None) -> list[dict]:
    with _conn(conn) as active:
        rows = active.execute(
            "SELECT * FROM job_validation_findings WHERE job_id=? ORDER BY id",
            (job_id,)).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        try:
            item["rows"] = json.loads(item.get("row_refs_json") or "[]")
        except ValueError:
            item["rows"] = []
        out.append(item)
    return out


def remove_files_by_role(job_id: int, role: str, *,
                         delete_on_disk: bool = False,
                         conn: sqlite3.Connection | None = None) -> int:
    """Delete a job's files for one role (e.g. regenerated converted files)."""
    with _conn(conn) as active, active:
        rows = active.execute(
            "SELECT id, path FROM job_files WHERE job_id=? AND role=?",
            (job_id, role)).fetchall()
        ids = [row[0] for row in rows]
        if ids:
            placeholders = ",".join("?" * len(ids))
            active.execute(
                f"DELETE FROM job_validation_findings WHERE job_id=? AND file_id IN ({placeholders})",
                [job_id, *ids])
        cur = active.execute(
            "DELETE FROM job_files WHERE job_id=? AND role=?", (job_id, role))
        paths = [row[1] for row in rows]
    if delete_on_disk:
        for path in paths:
            try:
                Path(path).unlink(missing_ok=True)
            except OSError:
                pass
    return int(cur.rowcount)


_DIFF_CHANGES = {"new", "removed", "increase", "decrease", "unchanged",
                 "unchanged_rate_changed_terms"}


def save_diff(job_id: int, summary: dict, rows: list[dict], *,
              conn: sqlite3.Connection | None = None) -> None:
    """Replace a job's diff rows and summary atomically."""
    stamp = summary.get("computed_at") or db.now_utc()
    with _conn(conn) as active, active:
        active.execute("DELETE FROM job_diff_rows WHERE job_id=?", (job_id,))
        active.execute("DELETE FROM job_diff_summary WHERE job_id=?", (job_id,))
        active.execute("DELETE FROM settings WHERE key=?",
                       (f"{_DIFF_DETAIL_PRUNED_PREFIX}{int(job_id)}",))
        active.executemany(
            "INSERT INTO job_diff_rows (job_id, prefix, change, old_inter, new_inter,"
            " old_intra, new_intra, old_indet, new_indet, pct_inter)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [(job_id, row["prefix"], row["change"], row.get("old_inter"),
              row.get("new_inter"), row.get("old_intra"), row.get("new_intra"),
              row.get("old_indet"), row.get("new_indet"), row.get("pct_inter"))
             for row in rows])
        active.execute(
            "INSERT OR REPLACE INTO job_diff_summary"
            " (job_id, active_deck_id, counts_json, avg_change_pct_json,"
            "  billing_terms_changed, computed_at) VALUES (?, ?, ?, ?, ?, ?)",
            (job_id, summary.get("active_deck_id"),
             json.dumps(summary.get("counts") or {}),
             json.dumps(summary["avg_change_pct"])
             if summary.get("avg_change_pct") is not None else None,
             int(summary.get("billing_terms_changed") or 0), stamp))


def clear_diff(job_id: int, *, conn: sqlite3.Connection | None = None) -> None:
    with _conn(conn) as active, active:
        active.execute("DELETE FROM job_diff_rows WHERE job_id=?", (job_id,))
        active.execute("DELETE FROM job_diff_summary WHERE job_id=?", (job_id,))
        active.execute("DELETE FROM settings WHERE key IN (?, ?)",
                       (f"diff_progress:{int(job_id)}",
                        f"{_DIFF_DETAIL_PRUNED_PREFIX}{int(job_id)}"))


_DIFF_PROGRESS_PREFIX = "diff_progress:"
_DIFF_DETAIL_PRUNED_PREFIX = "diff_detail_pruned:"
_TERMINAL_DIFF_STATUSES = ("active", "rolled_back")


def get_diff_detail_pruned(job_id: int, *,
                           conn: sqlite3.Connection | None = None) -> str | None:
    """When a terminal job's per-prefix diff rows were aged out, or ``None``."""
    with _conn(conn) as active:
        row = active.execute(
            "SELECT value FROM settings WHERE key=?",
            (f"{_DIFF_DETAIL_PRUNED_PREFIX}{int(job_id)}",)).fetchone()
    return str(row[0]) if row and row[0] else None


def prune_expired_diff_details(*, days: int | None = None, now: str | None = None,
                               conn: sqlite3.Connection | None = None) -> dict:
    """Drop aged per-prefix diff rows for finished tasks, keeping every summary.

    Only ``active`` and ``rolled_back`` jobs are eligible: a failed task can be retried and a
    task still awaiting review needs its rows. The summary and a timestamp stay behind so the
    Diff tab can explain that detail aged out instead of looking as if the diff was never run.
    """
    days = int(config.DIFF_DETAIL_RETENTION_DAYS if days is None else days)
    stamp = now or db.now_utc()
    cutoff = (dt.datetime.strptime(stamp, config.UTC_FORMAT).replace(tzinfo=dt.timezone.utc)
              - dt.timedelta(days=max(0, days))).strftime(config.UTC_FORMAT)
    placeholders = ",".join("?" * len(_TERMINAL_DIFF_STATUSES))
    pruned_jobs: list[int] = []
    pruned_rows = 0
    with _conn(conn) as active, active:
        rows = active.execute(
            f"SELECT j.id FROM jobs j WHERE j.status IN ({placeholders})"
            " AND j.updated_at <= ?"
            " AND EXISTS (SELECT 1 FROM job_diff_rows d WHERE d.job_id = j.id)"
            " ORDER BY j.id", [*_TERMINAL_DIFF_STATUSES, cutoff]).fetchall()
        for row in rows:
            job_id = int(row["id"])
            removed = active.execute(
                "DELETE FROM job_diff_rows WHERE job_id=?", (job_id,)).rowcount
            active.execute(
                "INSERT INTO settings(key, value) VALUES(?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (f"{_DIFF_DETAIL_PRUNED_PREFIX}{job_id}", stamp))
            pruned_jobs.append(job_id)
            pruned_rows += max(0, int(removed))
    return {"jobs": len(pruned_jobs), "rows": pruned_rows, "job_ids": pruned_jobs,
            "cutoff": cutoff}


def set_diff_progress(job_id: int, state: str, *, rows: int | None = None,
                      error: str | None = None, updated_at: str | None = None,
                      conn: sqlite3.Connection | None = None) -> dict:
    """Store a small UI progress record for the worker's background diff."""
    record = {"state": str(state), "rows": rows, "error": error,
              "updated_at": updated_at or db.now_utc()}
    with _conn(conn) as active, active:
        active.execute(
            "INSERT INTO settings(key, value) VALUES(?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (f"{_DIFF_PROGRESS_PREFIX}{int(job_id)}", json.dumps(record)))
    return record


_JOB_PROGRESS_PREFIX = "job_progress:"


def set_job_progress(job_id: int, state: str, *, stage: str | None = None,
                     position: int | None = None, total: int | None = None,
                     error: str | None = None, updated_at: str | None = None,
                     conn: sqlite3.Connection | None = None) -> dict:
    """Store a small UI record for background upload conversion progress."""
    record = {"state": str(state), "stage": stage, "position": position,
              "total": total, "error": error, "updated_at": updated_at or db.now_utc()}
    with _conn(conn) as active, active:
        active.execute(
            "INSERT INTO settings(key, value) VALUES(?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (f"{_JOB_PROGRESS_PREFIX}{int(job_id)}", json.dumps(record)))
    return record


def get_job_progress(job_id: int, *,
                     conn: sqlite3.Connection | None = None) -> dict | None:
    with _conn(conn) as active:
        row = active.execute("SELECT value FROM settings WHERE key=?",
                             (f"{_JOB_PROGRESS_PREFIX}{int(job_id)}",)).fetchone()
    if row is None:
        return None
    try:
        item = json.loads(row[0])
    except ValueError:
        return None
    return item if isinstance(item, dict) else None


def clear_in_progress_marks(*, conn: sqlite3.Connection | None = None) -> int:
    """Remove queued/running job/diff progress records left by a stopped worker."""
    with _conn(conn) as active, active:
        rows = active.execute(
            "SELECT key, value FROM settings"
            " WHERE key LIKE 'job_progress:%' OR key LIKE 'diff_progress:%'").fetchall()
        stale: list[str] = []
        for row in rows:
            key = row[0]
            try:
                data = json.loads(row[1])
            except (TypeError, ValueError):
                continue
            if isinstance(data, dict) and data.get("state") in ("queued", "running"):
                stale.append(key)
        for key in stale:
            active.execute("DELETE FROM settings WHERE key=?", (key,))
        return len(stale)


def get_diff_progress(job_id: int, *,
                      conn: sqlite3.Connection | None = None) -> dict | None:
    with _conn(conn) as active:
        row = active.execute("SELECT value FROM settings WHERE key=?",
                             (f"{_DIFF_PROGRESS_PREFIX}{int(job_id)}",)).fetchone()
    if row is None:
        return None
    try:
        item = json.loads(row[0])
    except ValueError:
        return None
    return item if isinstance(item, dict) else None


def get_diff_summary(job_id: int, *,
                     conn: sqlite3.Connection | None = None) -> dict | None:
    with _conn(conn) as active:
        row = active.execute("SELECT * FROM job_diff_summary WHERE job_id=?",
                             (job_id,)).fetchone()
    if row is None:
        return None
    item = dict(row)
    try:
        item["counts"] = json.loads(item.get("counts_json") or "{}")
    except ValueError:
        item["counts"] = {}
    try:
        item["avg_change_pct"] = (json.loads(item["avg_change_pct_json"])
                                  if item.get("avg_change_pct_json") else None)
    except ValueError:
        item["avg_change_pct"] = None
    return item


def query_diff_rows(job_id: int, *, change: str | None = None, q: str | None = None,
                    npa: str | None = None, nxx: str | None = None,
                    sort: str = "prefix", order: str = "asc", page: int = 1,
                    page_size: int = 100,
                    conn: sqlite3.Connection | None = None) -> tuple[list[dict], int]:
    page = max(1, int(page or 1))
    page_size = min(500, max(1, int(page_size or 100)))
    clauses = ["job_id = ?"]
    params: list = [job_id]
    if change == "unchanged":
        clauses.append("change IN ('unchanged', 'unchanged_rate_changed_terms')")
    elif change == "changed":
        clauses.append("change NOT IN ('unchanged', 'unchanged_rate_changed_terms')")
    elif change in _DIFF_CHANGES:
        clauses.append("change = ?")
        params.append(change)
    text = str(q or "").strip()
    digits_q = "".join(ch for ch in text if ch.isdigit())
    if digits_q:
        clauses.append("prefix LIKE ?")
        params.append(f"%{digits_q}%")
    elif text:
        clauses.append("prefix LIKE ?")
        params.append(f"%{text}%")
    npa_digits = "".join(ch for ch in str(npa or "") if ch.isdigit())
    if npa_digits:
        clauses.append(
            "substr(prefix, CASE WHEN substr(prefix, 1, 1) = '1' THEN 2 ELSE 1 END, 3) = ?")
        params.append(npa_digits)
    nxx_digits = "".join(ch for ch in str(nxx or "") if ch.isdigit())
    if nxx_digits:
        clauses.append("substr(prefix, -3) = ?")
        params.append(nxx_digits)
    where = " WHERE " + " AND ".join(clauses)
    sort_col = "CAST(pct_inter AS REAL)" if sort == "pct" else "prefix"
    direction = "DESC" if str(order).lower() == "desc" else "ASC"
    order_by = f"{sort_col} IS NULL, {sort_col} {direction}, prefix ASC"
    with _conn(conn) as active:
        total = int(active.execute(
            "SELECT COUNT(*) FROM job_diff_rows" + where, params).fetchone()[0])
        rows = active.execute(
            "SELECT prefix, change, old_inter, new_inter, old_intra, new_intra,"
            " old_indet, new_indet, pct_inter FROM job_diff_rows"
            + where + f" ORDER BY {order_by} LIMIT ? OFFSET ?",
            [*params, page_size, (page - 1) * page_size]).fetchall()
        return [dict(row) for row in rows], total


def list_diff_rows(job_id: int, *,
                   conn: sqlite3.Connection | None = None) -> list[dict]:
    with _conn(conn) as active:
        rows = active.execute(
            "SELECT prefix, change, old_inter, new_inter, old_intra, new_intra,"
            " old_indet, new_indet, pct_inter FROM job_diff_rows"
            " WHERE job_id=? ORDER BY prefix", (job_id,)).fetchall()
        return [dict(row) for row in rows]


_DIFF_RATE_PAIRS = {
    "inter": ("old_inter", "new_inter"),
    "intra": ("old_intra", "new_intra"),
    "indeterminate": ("old_indet", "new_indet"),
}


def diff_rate_values(job_id: int, metric: str = "inter", *,
                     conn: sqlite3.Connection | None = None) -> dict:
    """Old/new rate text for every diff row, for the comparison histogram.

    ``None`` means the prefix was absent from that deck; an empty/invalid string is kept so the
    histogram can report it as an invalid rate instead of silently dropping a real row.
    """
    old_col, new_col = _DIFF_RATE_PAIRS.get(str(metric or "").lower(),
                                             _DIFF_RATE_PAIRS["inter"])
    with _conn(conn) as active:
        rows = active.execute(
            f"SELECT {old_col}, {new_col} FROM job_diff_rows"
            " WHERE job_id=? ORDER BY prefix", (job_id,)).fetchall()
    old_values = [row[0] for row in rows if row[0] is not None]
    new_values = [row[1] for row in rows if row[1] is not None]
    return {"old": old_values, "new": new_values, "rows": len(rows)}


def query_events(*, job_id: int | None = None, actor: str | None = None,
                 action: str | None = None, ts_from: str | None = None,
                 ts_to: str | None = None, page: int = 1, page_size: int = 100,
                 conn: sqlite3.Connection | None = None) -> tuple[list[dict], int]:
    """Filtered, newest-first audit rows; ``ts_from`` inclusive, ``ts_to`` exclusive."""
    page = max(1, int(page or 1))
    page_size = min(500, max(1, int(page_size or 100)))
    clauses = ["1=1"]
    params: list = []
    if job_id is not None:
        clauses.append("job_id = ?")
        params.append(int(job_id))
    if actor:
        clauses.append("actor LIKE ?")
        params.append(f"%{actor}%")
    if action:
        clauses.append("action LIKE ?")
        params.append(f"%{action}%")
    if ts_from:
        clauses.append("ts >= ?")
        params.append(str(ts_from))
    if ts_to:
        clauses.append("ts < ?")
        params.append(str(ts_to))
    where = " WHERE " + " AND ".join(clauses)
    with _conn(conn) as active:
        total = int(active.execute(
            "SELECT COUNT(*) FROM job_events" + where, params).fetchone()[0])
        rows = active.execute(
            "SELECT * FROM job_events" + where
            + " ORDER BY id DESC LIMIT ? OFFSET ?",
            [*params, page_size, (page - 1) * page_size]).fetchall()
        return [dict(row) for row in rows], total


_ATTENTION_ORDER = (
    "CASE j.status"
    " WHEN 'draft' THEN 0 WHEN 'needs_input' THEN 0 WHEN 'failed' THEN 0"
    " WHEN 'ready_for_review' THEN 1"
    " WHEN 'scheduled' THEN 2 WHEN 'uploaded' THEN 2"
    " ELSE 3 END"
)


QUEUE_SORTS = ("newest", "oldest", "attention")


def queue_jobs(*, statuses=None, trunk_id=None, q=None, page: int = 1,
               page_size: int = 100, sort: str = "newest", include_archived: bool = False,
               conn: sqlite3.Connection | None = None) -> tuple[list[dict], int]:
    """Filtered, sortable, paginated queue rows; returns ``(rows, total)``."""
    statuses = [s for s in (statuses or []) if s in STATUSES]
    sort = sort if sort in QUEUE_SORTS else "newest"
    page = max(1, int(page or 1))
    page_size = min(500, max(1, int(page_size or 100)))
    clauses: list[str] = []
    params: list = []
    if not include_archived:
        clauses.append("j.archived_at IS NULL")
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
        if sort == "oldest":
            order_by = "j.created_at ASC, j.id ASC"
        elif sort == "attention":
            order_by = f"{_ATTENTION_ORDER}, j.id DESC"
        else:
            order_by = "j.created_at DESC, j.id DESC"
        rows = active.execute(
            "SELECT j.*, t.name AS trunk_name, c.name AS carrier_name,"
            " (SELECT COUNT(*) FROM job_files jf WHERE jf.job_id = j.id) AS file_count"
            + base_from + where
            + f" ORDER BY {order_by} LIMIT ? OFFSET ?",
            [*params, page_size, (page - 1) * page_size]).fetchall()
        return [dict(row) for row in rows], total
