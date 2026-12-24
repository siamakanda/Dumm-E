"""Job detail route context, page renderers and shared notices."""
from __future__ import annotations

import datetime as dt
import json
from urllib.parse import quote

from fastapi import Request
from fastapi.responses import HTMLResponse, RedirectResponse

import approvals
import assignments
import config
import db
import deck_ownership
import directory
import jobs
import learning
from webapp.deps import render
from webapp.routes.job_diff_view import _review_diff_context
from webapp.routes.job_status import (_default_schedule_values, _discard_command,
                                      _extracted, _is_reprocess_needed, _job_or_404,
                                      _relative_utc, _rollback_command, _schedule_echo,
                                      _should_poll, _steps, assignment_for_job)

__all__ = ["_default_schedule_values"]

DIFF_PAGE_SIZE = 100
EDITABLE_STATUSES = {"draft", "needs_input", "ready_for_review", "failed"}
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


def _event_detail(event: dict) -> dict:
    try:
        detail = json.loads(event.get("details_json") or "{}")
    except ValueError:
        return {}
    return detail if isinstance(detail, dict) else {}


def _discard_failed(events) -> str | None:
    """The latest discard outcome: an error message when the worker failed, else ``None``."""
    for event in reversed(events):
        action = event.get("action")
        if action not in ("discard_requested", "discard_failed"):
            continue
        if action == "discard_failed":
            return _event_detail(event).get("error") or "unknown error"
        return None
    return None


def _rollback_note(events):
    """Display note for the latest rollback: was the old deck deleted, kept or skipped?"""
    for event in reversed(events):
        if event.get("action") != "rolled_back":
            continue
        detail = _event_detail(event)
        deck_id = detail.get("deck_id")
        if detail.get("deck_deleted"):
            return ("ok", f"Rolled-back deck #{deck_id} was deleted from the switch.")
        if detail.get("deck_delete_error"):
            return ("warn", f"Rollback complete, but deck #{deck_id} was kept - delete failed "
                            f"({detail['deck_delete_error']}).")
        if detail.get("deck_delete_skipped"):
            return ("warn", f"Rollback complete, but deck #{deck_id} was kept: "
                            f"{detail['deck_delete_skipped']}.")
        return None
    return None


def _schedule_defaults(job: dict, job_assignment, now_moment: dt.datetime) -> tuple[str, str]:
    if (job_assignment
            and job_assignment.get("status") in (assignments.PENDING, assignments.RUNNING)):
        run_at = str(job_assignment.get("run_at") or "")
        if "T" in run_at:
            return run_at[:10], run_at[11:16]
    return _default_schedule_values(job.get("effective_date"), now_moment)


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
    job_assignment = assignment_for_job(job_id)
    now_moment = dt.datetime.now(dt.timezone.utc)
    default_date, default_time = _schedule_defaults(job, job_assignment, now_moment)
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
    discard_failed = _discard_failed(events)
    rollback_note = _rollback_note(events)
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
    job_assignment = assignment_for_job(job_id)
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


def _attachment_disposition(filename: str) -> str:
    clean = str(filename).replace('"', "").replace("\r", "").replace("\n", "") or "file"
    ascii_name = clean.encode("ascii", "ignore").decode("ascii") or "file"
    return f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{quote(clean)}'

