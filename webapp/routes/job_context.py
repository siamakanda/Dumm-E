"""Job detail route helpers, task pages and actions."""
from __future__ import annotations

import datetime as dt
import json
import math
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import quote, urlencode

from fastapi import HTTPException, Request
from fastapi.responses import (HTMLResponse, RedirectResponse)

import approvals
import assignments
import commands
import config
import dates
import db
import deck_ownership
import directory
import jobs
import learning
import preview
from cleaner import read_clean
from mapper import resolve_columns
from webapp.deps import render

DIFF_PAGE_SIZE = 100
DIFF_CHANGES = (("all", "All Results"), ("changed", "Changes Only"),
                ("new", "New"), ("removed", "Removed"),
                ("increase", "Rate Increased"), ("decrease", "Rate Decreased"),
                ("unchanged", "No Rate Change"))
EDITABLE_STATUSES = {"draft", "needs_input", "ready_for_review", "failed"}
STEP_LABELS = ("Review Deck", "Activate")
NOTICES = {
    "activation_now_queued": (
        "Activation queued — the worker will switch the trunk to this deck now."),
    "inputs_collected": "Inputs collected — processing starts automatically after upload.",
    "processing_started": "Processing started — conversion and rate diff will run once; this page updates automatically.",
    "reprocess_started": "Reprocessing started — conversion and rate diff will run once.",
    "inputs_saved": "Saved inputs — not processed yet. Click Start processing when inputs are complete.",
    "inputs_changed": "Saved inputs — preview and diff are now stale. Click Reprocess deck when ready.",
    "inputs_unchanged": "Saved — inputs are unchanged.",
    "inputs_nothing_to_process": "Nothing to process — inputs have not changed.",
    "understood_requeued": "Saved — changes re-queued for conversion.",
    "understood_kept": "Saved — fields unchanged; preview and diff kept.",
    "understood_saved": "Saved.",
    "mapping_requeued": "Mapping saved — job re-queued.",
    "mapping_kept": "Mapping unchanged — preview and diff kept.",
    "mapping_saved": "Mapping saved.",
    "approved": "Approved — the worker will create and upload the deck.",
    "approved_immediate": (
        "Approved — the worker will create, upload and activate the deck immediately."),
    "approved_scheduled": (
        "Approved — the worker will create, upload and schedule the deck for activation."),
    "rejected": "Job rejected.",
    "scheduled": "Activation scheduled.",
    "schedule_cancelled": "Schedule cancelled.",
    "rollback_requested": "Rollback requested — waiting for the worker.",
    "diff_retry": "Rate comparison retry requested — the worker will recompute it.",
    "retry_queued": "Retry queued.",
    "publish_retry_queued": "Retry publish queued — the worker will resume publishing without reconverting.",
    "activation_rescheduled": "Activation rescheduled.",
    "task_archived": "Task archived and hidden from the default dashboard list.",
    "task_unarchived": "Task restored to the default dashboard list.",
    "file_removed": "Source file removed.",
    "discard_requested": (
        "Discard requested — the worker will remove the uploaded deck from the switch and "
        "delete this task."),
}


def _notice_text(code) -> str | None:
    return NOTICES.get(str(code or "").strip())


def _job_redirect(job_id: int, *, suffix: str = "", notice: str | None = None
                  ) -> RedirectResponse:
    target = f"/jobs/{job_id}{suffix}"
    if notice:
        target += f"?notice={notice}"
    return RedirectResponse(target, status_code=303)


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
    try:
        own_assignments = [row for row in assignments.list_all()
                           if row.get("job_id") == job_id]
    except Exception:  # noqa: BLE001 - status must render even if the queue is locked
        own_assignments = []
    active_own = [row for row in own_assignments
                  if row["status"] in (assignments.PENDING, assignments.RUNNING)]
    job_assignment = (max(active_own or own_assignments, key=lambda row: row["id"])
                      if (active_own or own_assignments) else None)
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
    for label, is_done in zip(STEP_LABELS, done):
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


def _context(job_id: int, *, errors=None, active_tab: str = "understood",
             values: dict | None = None, notice: str | None = None) -> dict:
    conn = db.connect()
    try:
        job = _job_or_404(job_id, conn)
        files = jobs.list_files(job_id, conn=conn)
        findings = jobs.list_findings(job_id, conn=conn)
        events = jobs.events_for(job_id, conn=conn)
        trunk = (directory.get_trunk(job["trunk_id"], conn=conn)
                 if job.get("trunk_id") is not None else None)
        trunks = directory.list_trunks(conn=conn)
        diff_summary = jobs.get_diff_summary(job_id, conn=conn)
        diff_detail_pruned_at = jobs.get_diff_detail_pruned(job_id, conn=conn)
        diff_progress = jobs.get_diff_progress(job_id, conn=conn)
        job_progress = jobs.get_job_progress(job_id, conn=conn)
        learning_review = (learning.rows_for_job(job_id, conn=conn)
                           if job["status"] in ("failed", "rolled_back")
                           else {"profiles": [], "aliases": [], "global_aliases": []})
        rollback_pending = _rollback_command(job_id, conn=conn)
        discard_pending = _discard_command(job_id, conn=conn)
    finally:
        conn.close()
    warnings = [f for f in findings if f["severity"] == "warn"]
    error_findings = [f for f in findings if f["severity"] == "error"]
    trunk_id = job.get("trunk_id")
    try:
        pending_on_trunk = (assignments.pending_for_trunk(int(trunk_id))
                            if trunk_id is not None else [])
    except Exception:  # noqa: BLE001 - panel must render even if the queue is locked
        pending_on_trunk = []
    pending_on_trunk = [
        row for row in pending_on_trunk
        if str(row.get("job_id") or "") != str(job_id)
    ]
    try:
        own_assignments = [row for row in assignments.list_all()
                           if row.get("job_id") == job_id]
    except Exception:  # noqa: BLE001
        own_assignments = []
    active_own = [row for row in own_assignments
                  if row["status"] in (assignments.PENDING, assignments.RUNNING)]
    job_assignment = (max(active_own or own_assignments, key=lambda row: row["id"])
                      if (active_own or own_assignments) else None)
    now_moment = dt.datetime.now(dt.timezone.utc)
    active_assignment = (job_assignment
                         if job_assignment
                         and job_assignment.get("status") in (assignments.PENDING,
                                                              assignments.RUNNING)
                         else None)
    if active_assignment and "T" in str(active_assignment.get("run_at") or ""):
        run_at = str(active_assignment["run_at"])
        default_date, default_time = run_at[:10], run_at[11:16]
    else:
        default_date, default_time = _default_schedule_values(
            job.get("effective_date"), now_moment)
    echo_text, _ = _schedule_echo(default_date, default_time, now_moment)
    diff_state = (diff_progress or {}).get("state")
    diff_pending = bool(
        diff_state in ("queued", "running")
        or (job["status"] == "ready_for_review"
            and bool(job.get("converted_row_count")) and diff_summary is None))
    conversion_pending = job["status"] == "received"
    values = values or {}
    editable = job["status"] in EDITABLE_STATUSES
    reprocess_needed = _is_reprocess_needed(job, files)
    startable = job["status"] in ("draft", "needs_input") or reprocess_needed
    form_trunk_id = values.get("trunk_id", job.get("trunk_id"))
    form_effective_date = values.get("effective_date", job.get("effective_date") or "")
    form_billing_cycle = values.get("billing_cycle", job.get("billing_cycle") or "")
    form_confirm = bool(values.get("confirm_billing_cycle",
                                   job.get("billing_cycle_confirmed")))
    form_merge = bool(values.get("merge_files", job.get("merge_files")))
    form_schedule_date = values.get("activate_date", default_date)
    form_schedule_time = values.get("activate_time", default_time)
    form_replace = bool(values.get("replace_existing", False))
    if values and ("activate_date" in values or "activate_time" in values):
        echo_text, _ = _schedule_echo(form_schedule_date, form_schedule_time, now_moment)
    review_activate_date = values.get("activate_date", form_schedule_date)
    review_activate_time = values.get("activate_time", form_schedule_time)
    review_schedule_echo, _ = _schedule_echo(
        review_activate_date, review_activate_time, now_moment)
    discard_failed = None
    for event in reversed(events):
        action = event.get("action")
        if action not in ("discard_requested", "discard_failed"):
            continue
        if action == "discard_failed":
            try:
                detail = json.loads(event.get("details_json") or "{}")
            except ValueError:
                detail = {}
            if not isinstance(detail, dict):
                detail = {}
            discard_failed = detail.get("error") or "unknown error"
        break
    rollback_note = None
    for event in reversed(events):
        if event.get("action") != "rolled_back":
            continue
        try:
            detail = json.loads(event.get("details_json") or "{}")
        except ValueError:
            detail = {}
        if not isinstance(detail, dict):
            detail = {}
        deck_id = detail.get("deck_id")
        if detail.get("deck_deleted"):
            rollback_note = (
                "ok", f"Rolled-back deck #{deck_id} was deleted from the switch.")
        elif detail.get("deck_delete_error"):
            rollback_note = (
                "warn", f"Rollback complete, but deck #{deck_id} was kept - delete failed "
                        f"({detail['deck_delete_error']}).")
        elif detail.get("deck_delete_skipped"):
            rollback_note = (
                "warn", f"Rollback complete, but deck #{deck_id} was kept: "
                        f"{detail['deck_delete_skipped']}.")
        break
    active_deck_id = diff_summary.get("active_deck_id") if diff_summary else None
    active_deck_name = (deck_ownership.name_for(active_deck_id)
                        if active_deck_id is not None else None)
    deck_name_value = approvals.deck_name_for(job, trunk)
    uploaded_deck_name = (job.get("requested_deck_name") or deck_name_value
                          or f"New Deck #{job_id}")
    previous_deck_id = job.get("previous_deck_id")
    previous_deck_name = (deck_ownership.name_for(previous_deck_id)
                          if previous_deck_id is not None else None)
    job_assignment_relative = (
        _relative_utc(job_assignment.get("run_at"), now_moment)
        if job_assignment else None)
    return {
        "job": job, "files": files, "findings": findings, "events": events,
        "trunk": trunk, "trunks": trunks, "extracted": _extracted(job),
        "steps": _steps(job, files), "active_tab": active_tab,
        "editable": editable, "notice": _notice_text(notice),
        "has_converted": any(f.get("role") == "converted" for f in files),
        "form_trunk_id": form_trunk_id,
        "form_effective_date": form_effective_date,
        "form_billing_cycle": form_billing_cycle,
        "default_billing_cycle": config.DEFAULT_BILLING_CYCLE,
        "form_confirm": form_confirm,
        "form_merge": form_merge,
        "source_files": [f for f in files if f["role"] == "original"],
        "form_schedule_date": form_schedule_date,
        "form_schedule_time": form_schedule_time,
        "form_replace": form_replace,
        "review_activation": values.get("activation_mode", "scheduled"),
        "review_activate_date": review_activate_date,
        "review_activate_time": review_activate_time,
        "review_schedule_echo": review_schedule_echo,
        "review_replace": bool(values.get("replace_existing", form_replace)),
        "acknowledged_warning_ids": set(values.get("acknowledged") or []),
        "delta_ack": bool(values.get("delta_ack", False)),
        "reject_reason": values.get("reject_reason", ""),
        "rollback_reason": values.get("rollback_reason", ""),
        "rollback_confirm": values.get("rollback_confirm", ""),
        "rollback_note": rollback_note,
        "deletable": job["status"] in jobs.DELETABLE_STATUSES,
        "archivable": job["status"] in ("active", "rolled_back"),
        "discardable": (job["status"] in jobs.DISCARDABLE_STATUSES
                        and not discard_pending),
        "discard_pending": discard_pending,
        "discard_failed": discard_failed,
        "retryable": job["status"] == "failed", "errors": errors or [],
        "diff_summary": diff_summary, "warnings": warnings,
        "active_deck_name": active_deck_name,
        "uploaded_deck_name": uploaded_deck_name,
        "previous_deck_name": previous_deck_name,
        "diff_detail_pruned_at": diff_detail_pruned_at,
        "diff_progress": diff_progress, "diff_pending": diff_pending,
        "job_progress": job_progress, "conversion_pending": conversion_pending,
        "error_findings": error_findings,
        "deck_name": deck_name_value,
        "approve_blockers": approvals.checklist(job, findings, diff_summary,
                                                trunk=trunk,
                                                diff_progress=diff_progress,
                                                reprocess_needed=reprocess_needed),
        "reprocess_needed": reprocess_needed,
        "startable": startable,
        "delta_ack_required": approvals.delta_full_warning(diff_summary),
        "pending_for_trunk": pending_on_trunk,
        "job_assignment": job_assignment,
        "job_assignment_relative": job_assignment_relative,
        "rollback_pending": rollback_pending,
        "polling": _should_poll(job, diff_pending=diff_pending,
                                rollback_pending=rollback_pending,
                                discard_pending=discard_pending),
        "oob_actions": False,
        "now_utc": now_moment.strftime(config.UTC_FORMAT),
        "default_date": default_date,
        "default_time": default_time,
        "schedule_echo": echo_text,
        "learning_review": learning_review,
        "show_mapping": (job["status"] in ("draft", "needs_input")
                         or bool(job.get("column_map_json")))
                        and any(f["role"] == "original" for f in files),
    }


def _delete_context(job_id: int) -> dict:
    conn = db.connect()
    try:
        job = _job_or_404(job_id, conn)
        files = jobs.list_files(job_id, conn=conn)
        trunk = (directory.get_trunk(job["trunk_id"], conn=conn)
                 if job.get("trunk_id") is not None else None)
        discard_pending = _discard_command(job_id, conn=conn)
    finally:
        conn.close()
    status = job["status"]
    if status in jobs.DELETABLE_STATUSES:
        action_kind = "delete"
    elif discard_pending:
        action_kind = "pending"
    elif status in jobs.DISCARDABLE_STATUSES:
        action_kind = "discard"
    else:
        action_kind = "blocked"
    try:
        own_assignments = [row for row in assignments.list_all()
                           if row.get("job_id") == job_id]
    except Exception:  # noqa: BLE001 - page must render even if the queue is locked
        own_assignments = []
    active_own = [row for row in own_assignments
                  if row["status"] in (assignments.PENDING, assignments.RUNNING)]
    job_assignment = (max(active_own or own_assignments, key=lambda row: row["id"])
                      if (active_own or own_assignments) else None)
    job_assignment_relative = (
        _relative_utc(job_assignment.get("run_at"))
        if job_assignment and job_assignment.get("run_at") else None)
    deck_name = (job.get("requested_deck_name")
                 or approvals.deck_name_for(job, trunk)
                 or (f"Deck #{job['switch_deck_id']}"
                     if job.get("switch_deck_id") is not None else "—"))
    deck_owned = bool(
        job.get("switch_deck_id") is not None
        and deck_ownership.is_owned(job["switch_deck_id"]))
    return {
        "job": job, "files": files, "action_kind": action_kind,
        "deletable": action_kind in ("delete", "discard"),
        "errors": [], "trunk": trunk, "deck_name": deck_name,
        "job_assignment": job_assignment,
        "job_assignment_relative": job_assignment_relative,
        "deck_owned": deck_owned,
    }


def _render_delete_page(request: Request, job_id: int, *, errors=None,
                        status_code: int = 200) -> HTMLResponse:
    ctx = _delete_context(job_id)
    ctx["errors"] = errors or []
    return render(request, "jobs/delete.html", ctx, status_code=status_code)


def _render_understood(request: Request, job_id: int, *, errors=None,
                       values: dict | None = None, status_code: int = 200,
                       notice: str | None = None) -> HTMLResponse:
    ctx = _context(job_id, errors=errors, active_tab="upload", values=values,
                   notice=notice)
    return render(request, "jobs/upload.html", ctx, status_code=status_code)


REVIEW_DIFF_PAGE_SIZE = 12


def _affected_row_tables(ctx: dict, job_id: int) -> dict:
    """Read affected converted rows for finding row indexes (bounded inline table)."""
    files = ctx.get("files") or []
    converted = [f for f in files if f.get("role") == "converted"]
    by_id = {int(f["id"]): f for f in converted if f.get("id") is not None}
    fallback = converted[0] if len(converted) == 1 else None
    tables: dict = {}
    max_inline = 2000
    for finding in ctx.get("findings") or []:
        rows = finding.get("rows") or []
        if not rows:
            continue
        target = by_id.get(finding.get("file_id")) or fallback
        if not target:
            continue
        path = Path(str(target.get("path") or ""))
        if not path.is_file():
            continue
        data = preview.read_selected_rows(path, rows, limit=max_inline)
        if data["rows"]:
            tables[int(finding["id"])] = {
                "columns": data["columns"],
                "rows": data["rows"],
                "total": len(rows),
                "truncated": len(rows) > max_inline,
            }
    return tables


def _review_diff_context(request: Request, job_id: int, ctx: dict) -> None:
    """Add the compact review-screen diff table and coverage numbers."""
    summary = ctx.get("diff_summary")
    counts = (summary or {}).get("counts") or {}
    ctx["summary"] = summary
    ctx["delta_warning"] = approvals.delta_full_warning(summary)
    ctx["review_counts"] = counts
    ctx["review_unavailable"] = bool(summary and counts.get("unavailable"))
    active_count = int(counts.get("active_prefix_count") or 0)
    prefix_count = int(counts.get("prefix_count") or 0)
    ctx["coverage"] = {
        "prefix_count": prefix_count,
        "active_prefix_count": active_count,
        "difference": prefix_count - active_count,
        "pct": (100.0 * prefix_count / active_count) if active_count else None,
    }
    ctx["diff_changes"] = DIFF_CHANGES
    ctx["finding_tables"] = _affected_row_tables(ctx, job_id)
    ctx["review_has_rate_changes"] = any(
        int(counts.get(key) or 0) > 0
        for key in ("new", "removed", "increase", "decrease"))
    ctx["review_no_rate_changes"] = bool(
        summary and not counts.get("unavailable")
        and not ctx["review_has_rate_changes"]
        and int(counts.get("unchanged") or 0) > 0)
    ctx["review_change"] = "all"
    ctx["review_q"] = ""
    ctx["review_npa"] = ""
    ctx["review_nxx"] = ""
    ctx["review_rows"] = []
    ctx["review_total"] = 0
    ctx["review_page"] = 1
    ctx["review_pages"] = 1
    ctx["review_first_href"] = None
    ctx["review_prev_href"] = None
    ctx["review_next_href"] = None
    ctx["review_last_href"] = None
    ctx["review_clear_href"] = f"/jobs/{job_id}/review#review-diff"
    if not summary or counts.get("unavailable"):
        return
    q = request.query_params.get("q", "").strip()
    npa = "".join(ch for ch in str(request.query_params.get("npa") or "") if ch.isdigit())
    nxx = "".join(ch for ch in str(request.query_params.get("nxx") or "") if ch.isdigit())
    change = request.query_params.get("change", "all").strip().lower()
    allowed_changes = {key for key, _ in DIFF_CHANGES}
    if change not in allowed_changes:
        change = "all"
    raw_page = request.query_params.get("page", "1")
    page = int(raw_page) if raw_page.isdigit() and int(raw_page) > 0 else 1
    rows, total = jobs.query_diff_rows(
        job_id, change=None if change == "all" else change, q=q,
        npa=npa or None, nxx=nxx or None,
        page=page, page_size=REVIEW_DIFF_PAGE_SIZE)
    pages = max(1, math.ceil(total / REVIEW_DIFF_PAGE_SIZE)) if total else 1
    if total and page > pages:
        page = pages
        rows, total = jobs.query_diff_rows(
            job_id, change=None if change == "all" else change, q=q,
            npa=npa or None, nxx=nxx or None,
            page=page, page_size=REVIEW_DIFF_PAGE_SIZE)

    def _url(page_number: int, *, anchor: bool = True) -> str:
        pairs: list[tuple[str, str]] = []
        if change != "all":
            pairs.append(("change", change))
        if q:
            pairs.append(("q", q))
        if npa:
            pairs.append(("npa", npa))
        if nxx:
            pairs.append(("nxx", nxx))
        if page_number > 1:
            pairs.append(("page", str(page_number)))
        query = urlencode(pairs)
        target = f"/jobs/{job_id}/review" + (f"?{query}" if query else "")
        return target + ("#review-diff" if anchor else "")

    ctx.update({
        "review_change": change,
        "review_q": q,
        "review_npa": npa,
        "review_nxx": nxx,
        "review_rows": rows,
        "review_total": total,
        "review_page": page,
        "review_pages": pages,
        "review_first_href": _url(1) if page > 1 else None,
        "review_prev_href": _url(page - 1) if page > 1 else None,
        "review_next_href": _url(page + 1) if page < pages else None,
        "review_last_href": _url(pages) if page < pages else None,
        "review_clear_href": _url(1, anchor=False),
    })


def _render_review(request: Request, job_id: int, *, errors=None,
                   values: dict | None = None, status_code: int = 200,
                   notice: str | None = None) -> HTMLResponse:
    ctx = _context(job_id, errors=errors, active_tab="review", values=values,
                   notice=notice)
    _review_diff_context(request, job_id, ctx)
    return render(request, "jobs/review.html", ctx, status_code=status_code)


def _render_activate_page(request: Request, job_id: int, *, errors=None,
                          values: dict | None = None, status_code: int = 200,
                          notice: str | None = None) -> HTMLResponse:
    ctx = _context(job_id, errors=errors, active_tab="activate", values=values,
                   notice=notice)
    return render(request, "jobs/activate.html", ctx, status_code=status_code)


def _render_schedule_page(request: Request, job_id: int, *, errors=None,
                          values: dict | None = None, status_code: int = 200,
                          notice: str | None = None) -> HTMLResponse:
    """Backward-compatible alias: scheduling now lives on the Activate step."""
    return _render_activate_page(request, job_id, errors=errors, values=values,
                                 status_code=status_code, notice=notice)


def _render_rollback_page(request: Request, job_id: int, *, errors=None,
                          values: dict | None = None, status_code: int = 200,
                          notice: str | None = None) -> HTMLResponse:
    ctx = _context(job_id, errors=errors, active_tab="rollback", values=values,
                   notice=notice)
    return render(request, "jobs/rollback_page.html", ctx, status_code=status_code)


def _parse_mapping(source) -> tuple[dict, dict, list[str]]:
    errors: list[str] = []
    column_map: dict[str, str | None] = {}
    for target in learning.MAPPING_TARGETS:
        value = str(source.get(f"map_{target}") or "").strip()
        column_map[target] = value or None
    missing = [target for target in learning.REQUIRED_TARGETS if not column_map.get(target)]
    if missing:
        errors.append(f"Map the required target(s): {', '.join(missing)}.")
    transforms: dict = {}
    if str(source.get("strip_currency") or "").strip().lower() in ("1", "on", "true", "yes"):
        transforms["strip_currency"] = True
    rate_scale = str(source.get("rate_scale") or "").strip()
    if rate_scale:
        try:
            factor = Decimal(rate_scale)
            if not factor.is_finite() or factor <= 0:
                raise InvalidOperation
            transforms["rate_scale"] = rate_scale
        except (InvalidOperation, ValueError):
            errors.append("rate scale must be a positive number.")
    return column_map, transforms, errors


def _source_preview(job_id: int) -> tuple[list[str], list[list[str]], str | None]:
    conn = db.connect()
    try:
        files = jobs.list_files(job_id, conn=conn)
    finally:
        conn.close()
    original = next((f for f in files if f["role"] == "original"), None)
    if original is None:
        return [], [], "this job has no original file to read"
    try:
        frame = read_clean(Path(original["path"]))
    except Exception as exc:  # noqa: BLE001 - show the message instead of crashing
        return [], [], f"could not read the source file: {exc}"
    headers = [str(header) for header in frame.columns]
    sample = frame.head(10).astype("string").fillna("")
    rows = [[str(cell) for cell in row] for row in sample.itertuples(index=False, name=None)]
    return headers, rows, None


def _mapping_context(job_id: int, *, errors=None, values=None) -> dict:
    context = _context(job_id, errors=errors, active_tab="mapping")
    context["show_mapping"] = True
    job = context["job"]
    headers, sample_rows, read_error = _source_preview(job_id)
    all_errors = list(errors or [])
    if read_error:
        all_errors.append(read_error)
    transform_values = job.get("transforms_json")
    transforms = {}
    if transform_values:
        try:
            transforms = json.loads(transform_values) or {}
        except ValueError:
            transforms = {}
    column_map: dict = {}
    if job.get("column_map_json"):
        try:
            column_map = json.loads(job["column_map_json"]) or {}
        except ValueError:
            column_map = {}
    if not column_map and headers:
        trunk = context.get("trunk")
        profile = learning.get_active_profile(
            trunk.get("carrier_id") if trunk else None, headers)
        if profile:
            column_map = profile.get("column_map") or {}
            transforms = profile.get("transforms") or transforms
        else:
            global_profile = learning.get_global_profile(headers)
            global_map = learning.resolve_global_mapping(headers)
            if global_profile:
                column_map = global_profile.get("column_map") or {}
            elif global_map:
                column_map = global_map
    if not column_map and headers:
        resolved = resolve_columns(headers)
        column_map = {target: (headers[resolved[target]]
                               if target in resolved and resolved[target] < len(headers)
                               else None)
                      for target in learning.MAPPING_TARGETS}
    if values:
        column_map = values.get("column_map") or column_map
        transforms = values.get("transforms") or transforms
    context.update({
        "headers": headers,
        "sample_rows": sample_rows,
        "map_values": {target: column_map.get(target) or ""
                       for target in learning.MAPPING_TARGETS},
        "targets": learning.MAPPING_TARGETS,
        "required_targets": learning.REQUIRED_TARGETS,
        "strip_currency": bool(transforms.get("strip_currency")),
        "rate_scale": str(transforms.get("rate_scale") or ""),
        "carrier_id": context["trunk"].get("carrier_id") if context.get("trunk") else None,
        "errors": all_errors,
    })
    return context


def _attachment_disposition(filename: str) -> str:
    clean = str(filename).replace('"', "").replace("\r", "").replace("\n", "") or "file"
    ascii_name = clean.encode("ascii", "ignore").decode("ascii") or "file"
    return f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{quote(clean)}'

