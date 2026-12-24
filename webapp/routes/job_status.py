"""Job status/poll view helpers shared by the task pages and actions."""
from __future__ import annotations

import datetime as dt
import json
import re

from fastapi import HTTPException

import approvals
import assignments
import commands
import config
import dates
import db
import directory
import jobs

STEP_LABELS = ("Review Deck", "Activate")


def _job_or_404(job_id: int, conn) -> dict:
    job = jobs.get_job(job_id, conn=conn)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    return job


def _parse_schedule(date_text, time_text) -> dt.datetime:
    day = dates.to_date(date_text)
    if day is None:
        raise ValueError("activation date must be a valid date (YYYY-MM-DD)")
    raw_time = str(time_text or "").strip() or "00:00"
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", raw_time)
    if not match:
        raise ValueError("activation time must look like HH:MM (UTC)")
    hour, minute = int(match.group(1)), int(match.group(2))
    if not (0 <= hour < 24 and 0 <= minute < 60):
        raise ValueError("activation time must look like HH:MM (UTC)")
    return dt.datetime(day.year, day.month, day.day, hour, minute,
                       tzinfo=dt.timezone.utc)


def _human_delta(delta: dt.timedelta) -> str:
    minutes = int(delta.total_seconds()) // 60
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    if days:
        return f"in {days} d {hours} h"
    if hours:
        return f"in {hours} h {minutes} m"
    return f"in {minutes} m"


def _relative_utc(stamp, now=None):
    try:
        moment = dt.datetime.strptime(str(stamp), config.UTC_FORMAT).replace(
            tzinfo=dt.timezone.utc)
    except (TypeError, ValueError):
        return None
    delta = moment - (now or dt.datetime.now(dt.timezone.utc))
    return _human_delta(delta) if delta.total_seconds() > 60 else "due now"


def _schedule_echo(date_text, time_text, now=None):
    now_moment = now or dt.datetime.now(dt.timezone.utc)
    try:
        moment = _parse_schedule(date_text, time_text)
    except ValueError as exc:
        return str(exc), None
    iso = moment.strftime(config.UTC_FORMAT)
    delta = moment - now_moment
    if delta.total_seconds() < 120:
        return (f"Will activate at {iso} (must be at least 2 minutes in the future)",
                moment)
    return f"Will activate at {iso} ({_human_delta(delta)})", moment


def _extracted(job: dict) -> list[dict]:
    try:
        data = json.loads(job.get("extracted_json") or "[]")
    except ValueError:
        return []
    return data if isinstance(data, list) else []


def _is_reprocess_needed(job: dict, files: list[dict]) -> bool:
    return job.get("status") == "ready_for_review" and jobs.reprocess_needed(job, files)


def _rollback_command(job_id: int, *, conn) -> dict | None:
    try:
        rows = commands.active_for_job(job_id, kind="rollback", conn=conn)
    except Exception:  # noqa: BLE001
        return None
    return rows[-1] if rows else None


def _discard_command(job_id: int, *, conn) -> dict | None:
    try:
        rows = commands.active_for_job(job_id, kind="discard_task", conn=conn)
    except Exception:  # noqa: BLE001
        return None
    return rows[-1] if rows else None


def _should_poll(job: dict, *, diff_pending: bool = False,
                 rollback_pending: dict | None = None,
                 discard_pending: dict | None = None) -> bool:
    status = job["status"]
    if status in ("received", "approved", "scheduled"):
        return True
    if status == "uploaded":
        return discard_pending is not None
    if status == "ready_for_review":
        return bool(diff_pending)
    if status == "active":
        return rollback_pending is not None
    return False


def assignment_for_job(job_id: int) -> dict | None:
    """Latest active (or else latest historical) assignment linked to this job."""
    try:
        own = [row for row in assignments.list_all() if row.get("job_id") == job_id]
    except Exception:  # noqa: BLE001 - the dashboard must render even if the queue is locked
        own = []
    active = [row for row in own
              if row["status"] in (assignments.PENDING, assignments.RUNNING)]
    return max(active or own, key=lambda row: row["id"]) if (active or own) else None


def _status_context(job_id: int) -> dict:
    conn = db.connect()
    try:
        job = _job_or_404(job_id, conn)
        files = jobs.list_files(job_id, conn=conn)
        trunk = (directory.get_trunk(job["trunk_id"], conn=conn)
                 if job.get("trunk_id") is not None else None)
        job_progress = jobs.get_job_progress(job_id, conn=conn)
        diff_progress = jobs.get_diff_progress(job_id, conn=conn)
        diff_summary = jobs.get_diff_summary(job_id, conn=conn)
        rollback_pending = _rollback_command(job_id, conn=conn)
        discard_pending = _discard_command(job_id, conn=conn)
    finally:
        conn.close()
    job_assignment = assignment_for_job(job_id)
    now_moment = dt.datetime.now(dt.timezone.utc)
    job_assignment_relative = (
        _relative_utc(job_assignment.get("run_at"), now_moment)
        if job_assignment else None)
    uploaded_deck_name = (job.get("requested_deck_name")
                          or approvals.deck_name_for(job, trunk)
                          or f"New Deck #{job_id}")
    diff_state = (diff_progress or {}).get("state")
    diff_pending = bool(
        diff_state in ("queued", "running")
        or (job["status"] == "ready_for_review"
            and bool(job.get("converted_row_count")) and diff_summary is None))
    conversion_pending = job["status"] == "received"
    return {
        "job": job, "files": files, "steps": _steps(job, files), "trunk": trunk,
        "job_progress": job_progress, "diff_progress": diff_progress,
        "diff_summary": diff_summary, "conversion_pending": conversion_pending,
        "diff_pending": diff_pending, "rollback_pending": rollback_pending,
        "discard_pending": discard_pending,
        "job_assignment": job_assignment,
        "job_assignment_relative": job_assignment_relative,
        "now_utc": now_moment.strftime(config.UTC_FORMAT),
        "uploaded_deck_name": uploaded_deck_name,
        "polling": _should_poll(job, diff_pending=diff_pending,
                                rollback_pending=rollback_pending,
                                discard_pending=discard_pending),
        "oob_actions": False, "errors": [],
    }


def _steps(job: dict, files: list[dict]) -> list[dict]:
    """The two-step operator task model: Review Deck -> Activate."""
    status = job["status"]
    reviewed = job.get("approved_at") is not None or status in (
        "approved", "uploaded", "scheduled", "active", "rolled_back")
    activated = status in ("active", "rolled_back")
    done = [reviewed, activated]
    steps = []
    current_assigned = False
    for label, is_done in zip(STEP_LABELS, done, strict=True):
        if is_done:
            state = "done"
        elif not current_assigned:
            current_assigned = True
            if status in ("failed", "needs_input"):
                state = status
            else:
                state = "current"
        else:
            state = "pending"
        steps.append({"label": label, "state": state})
    return steps


def _default_schedule_values(effective_date, now_moment: dt.datetime) -> tuple[str, str]:
    """A future-safe default activation date/time (UTC) for forms.

    Uses the effective date at 00:00 UTC when it is still far enough in the future; otherwise
    defaults to five minutes from now instead of a past timestamp that would fail validation.
    """
    candidate = None
    day = dates.to_date(effective_date) if effective_date else None
    if day is not None:
        candidate = dt.datetime(day.year, day.month, day.day, 0, 0, tzinfo=dt.timezone.utc)
    if candidate is None or candidate < now_moment + dt.timedelta(minutes=2):
        candidate = (now_moment + dt.timedelta(minutes=5)).replace(second=0, microsecond=0)
    return candidate.strftime("%Y-%m-%d"), candidate.strftime("%H:%M")

