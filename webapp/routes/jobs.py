"""Job detail, tabs, status polling, downloads and retry (DASHBOARD_PLAN D2)."""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import math
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import (FileResponse, HTMLResponse, RedirectResponse,
                               Response)

import approvals
import assignments
import commands
import config
import csvsafe
import dates
import db
import directory
import jobs
import learning
import notify
import preview
from cleaner import read_clean
from domain import parse_billing_cycle
from mapper import resolve_columns, to_template
from webapp.deps import csrf_protect, render

router = APIRouter()

STOP_POLLING = {"ready_for_review", "needs_input", "uploaded", "scheduled", "active",
                "failed", "rolled_back"}
DIFF_PAGE_SIZE = 100
DIFF_CHANGES = (("all", "All"), ("new", "New"), ("removed", "Removed"),
                ("increase", "Increase"), ("decrease", "Decrease"))
EDITABLE_STATUSES = {"draft", "needs_input", "ready_for_review", "failed"}
STEP_LABELS = ("Received", "Understood", "Converted", "Validated", "Reviewed", "Approved",
               "Deck created", "Uploaded & verified", "Scheduled", "Activated & verified")
NOTICES = {
    "inputs_collected": "Inputs collected — nothing has been processed yet. Review the inputs and click Start processing.",
    "processing_started": "Processing started — conversion and rate diff will run once.",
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
    "rejected": "Job rejected.",
    "scheduled": "Activation scheduled.",
    "schedule_cancelled": "Schedule cancelled.",
    "rollback_requested": "Rollback requested — waiting for the worker.",
    "diff_retry": "Diff retry requested — the worker will recompute it.",
    "retry_queued": "Retry queued.",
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


def _should_poll(job: dict, *, diff_pending: bool = False,
                 rollback_pending: dict | None = None) -> bool:
    status = job["status"]
    if status in ("received", "approved"):
        return True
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
        job_progress = jobs.get_job_progress(job_id, conn=conn)
        diff_progress = jobs.get_diff_progress(job_id, conn=conn)
        diff_summary = jobs.get_diff_summary(job_id, conn=conn)
        rollback_pending = _rollback_command(job_id, conn=conn)
    finally:
        conn.close()
    diff_state = (diff_progress or {}).get("state")
    diff_pending = bool(
        diff_state in ("queued", "running")
        or (job["status"] == "ready_for_review"
            and bool(job.get("converted_row_count")) and diff_summary is None))
    conversion_pending = bool(
        job["status"] == "received"
        and (job_progress or {}).get("state") in ("queued", "running"))
    return {
        "job": job, "files": files, "steps": _steps(job, files),
        "job_progress": job_progress, "diff_progress": diff_progress,
        "diff_summary": diff_summary, "conversion_pending": conversion_pending,
        "diff_pending": diff_pending, "rollback_pending": rollback_pending,
        "polling": _should_poll(job, diff_pending=diff_pending,
                                rollback_pending=rollback_pending),
        "oob_actions": False, "errors": [],
    }


def _steps(job: dict, files: list[dict]) -> list[dict]:
    status = job["status"]
    has_converted = any(f["role"] == "converted" for f in files)
    processed = has_converted or job.get("converted_row_count") is not None or status in (
        "ready_for_review", "approved", "uploaded", "scheduled", "active", "rolled_back")
    reviewed = job.get("approved_at") is not None or status in (
        "approved", "uploaded", "scheduled", "active", "rolled_back")
    approved = reviewed and status in ("approved", "uploaded", "scheduled", "active",
                                       "rolled_back")
    deck_created = job.get("switch_deck_id") is not None or status in (
        "uploaded", "scheduled", "active", "rolled_back")
    uploaded = status in ("uploaded", "scheduled", "active", "rolled_back")
    scheduled = status in ("scheduled", "active", "rolled_back")
    activated = status in ("active", "rolled_back")
    done = [True, processed, processed, processed, reviewed, approved, deck_created,
            uploaded, scheduled, activated]
    steps = []
    current_assigned = False
    for label, is_done in zip(STEP_LABELS, done):
        if is_done:
            state = "done"
        elif not current_assigned:
            current_assigned = True
            if status == "failed":
                state = "failed"
            elif status == "needs_input":
                state = "needs_input"
            else:
                state = "current"
        else:
            state = "pending"
        steps.append({"label": label, "state": state})
    return steps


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
        diff_progress = jobs.get_diff_progress(job_id, conn=conn)
        job_progress = jobs.get_job_progress(job_id, conn=conn)
        learning_review = (learning.rows_for_job(job_id, conn=conn)
                           if job["status"] in ("failed", "rolled_back")
                           else {"profiles": [], "aliases": []})
        rollback_pending = _rollback_command(job_id, conn=conn)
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
    default_date = job.get("effective_date") or now_moment.strftime("%Y-%m-%d")
    default_time = "00:00"
    echo_text, _ = _schedule_echo(default_date, default_time, now_moment)
    diff_state = (diff_progress or {}).get("state")
    diff_pending = bool(
        diff_state in ("queued", "running")
        or (job["status"] == "ready_for_review"
            and bool(job.get("converted_row_count")) and diff_summary is None))
    conversion_pending = bool(
        job["status"] == "received"
        and (job_progress or {}).get("state") in ("queued", "running"))
    values = values or {}
    editable = job["status"] in EDITABLE_STATUSES
    reprocess_needed = _is_reprocess_needed(job, files)
    startable = job["status"] in ("draft", "needs_input") or reprocess_needed
    form_trunk_id = values.get("trunk_id", job.get("trunk_id"))
    form_effective_date = values.get("effective_date", job.get("effective_date") or "")
    form_billing_cycle = values.get("billing_cycle", job.get("billing_cycle") or "")
    form_confirm = bool(values.get("confirm_billing_cycle",
                                   job.get("billing_cycle_confirmed")))
    form_schedule_date = values.get("activate_date", default_date)
    form_schedule_time = values.get("activate_time", default_time)
    form_replace = bool(values.get("replace_existing", False))
    if values and ("activate_date" in values or "activate_time" in values):
        echo_text, _ = _schedule_echo(form_schedule_date, form_schedule_time, now_moment)
    return {
        "job": job, "files": files, "findings": findings, "events": events,
        "trunk": trunk, "trunks": trunks, "extracted": _extracted(job),
        "steps": _steps(job, files), "active_tab": active_tab,
        "editable": editable, "notice": _notice_text(notice),
        "form_trunk_id": form_trunk_id,
        "form_effective_date": form_effective_date,
        "form_billing_cycle": form_billing_cycle,
        "form_confirm": form_confirm,
        "form_schedule_date": form_schedule_date,
        "form_schedule_time": form_schedule_time,
        "form_replace": form_replace,
        "selected_deck_type": values.get("deck_type"),
        "acknowledged_warning_ids": set(values.get("acknowledged") or []),
        "delta_ack": bool(values.get("delta_ack", False)),
        "reject_reason": values.get("reject_reason", ""),
        "rollback_reason": values.get("rollback_reason", ""),
        "rollback_confirm": values.get("rollback_confirm", ""),
        "retryable": job["status"] == "failed", "errors": errors or [],
        "diff_summary": diff_summary, "warnings": warnings,
        "diff_progress": diff_progress, "diff_pending": diff_pending,
        "job_progress": job_progress, "conversion_pending": conversion_pending,
        "error_findings": error_findings,
        "deck_name": approvals.deck_name_for(job, trunk),
        "approve_blockers": approvals.checklist(job, findings, diff_summary,
                                                trunk=trunk,
                                                diff_progress=diff_progress,
                                                reprocess_needed=reprocess_needed),
        "reprocess_needed": reprocess_needed,
        "startable": startable,
        "delta_ack_required": approvals.delta_full_warning(diff_summary),
        "pending_for_trunk": pending_on_trunk,
        "job_assignment": job_assignment,
        "rollback_pending": rollback_pending,
        "polling": _should_poll(job, diff_pending=diff_pending,
                                rollback_pending=rollback_pending),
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


def _render_understood(request: Request, job_id: int, *, errors=None,
                       values: dict | None = None, status_code: int = 200,
                       notice: str | None = None) -> HTMLResponse:
    ctx = _context(job_id, errors=errors, active_tab="understood", values=values,
                   notice=notice)
    return render(request, "jobs/understood.html", ctx, status_code=status_code)


def _render_review(request: Request, job_id: int, *, errors=None,
                   values: dict | None = None, status_code: int = 200,
                   notice: str | None = None) -> HTMLResponse:
    ctx = _context(job_id, errors=errors, active_tab="review", values=values,
                   notice=notice)
    return render(request, "jobs/review.html", ctx, status_code=status_code)


def _render_schedule_page(request: Request, job_id: int, *, errors=None,
                          values: dict | None = None, status_code: int = 200,
                          notice: str | None = None) -> HTMLResponse:
    ctx = _context(job_id, errors=errors, active_tab="schedule", values=values,
                   notice=notice)
    return render(request, "jobs/schedule_page.html", ctx, status_code=status_code)


def _render_rollback_page(request: Request, job_id: int, *, errors=None,
                          values: dict | None = None, status_code: int = 200,
                          notice: str | None = None) -> HTMLResponse:
    ctx = _context(job_id, errors=errors, active_tab="rollback", values=values,
                   notice=notice)
    return render(request, "jobs/rollback_page.html", ctx, status_code=status_code)


@router.get("/jobs/{job_id}/review", response_class=HTMLResponse)
def job_review(request: Request, job_id: int) -> HTMLResponse:
    return _render_review(request, job_id,
                          notice=request.query_params.get("notice"))


@router.get("/jobs/{job_id}/schedule", response_class=HTMLResponse)
def job_schedule_page(request: Request, job_id: int) -> HTMLResponse:
    return _render_schedule_page(request, job_id,
                                 notice=request.query_params.get("notice"))


@router.get("/jobs/{job_id}/rollback", response_class=HTMLResponse)
def job_rollback_page(request: Request, job_id: int) -> HTMLResponse:
    return _render_rollback_page(request, job_id,
                                 notice=request.query_params.get("notice"))


@router.get("/jobs/{job_id}", response_class=HTMLResponse)
def job_detail(request: Request, job_id: int) -> HTMLResponse:
    return _render_understood(request, job_id, notice=request.query_params.get("notice"))


@router.get("/jobs/{job_id}/understood", response_class=HTMLResponse)
def job_understood(request: Request, job_id: int) -> HTMLResponse:
    return _render_understood(request, job_id, notice=request.query_params.get("notice"))


@router.post("/jobs/{job_id}/understood", response_class=HTMLResponse,
             dependencies=[Depends(csrf_protect)])
def job_understood_save(
    request: Request,
    job_id: int,
    trunk_id: str = Form(""),
    effective_date: str = Form(""),
    billing_cycle: str = Form(""),
    confirm_billing_cycle: str = Form(""),
) -> HTMLResponse:
    user = request.session.get("user") or "operator"
    conn = db.connect()
    try:
        job = _job_or_404(job_id, conn)
        if job["status"] not in EDITABLE_STATUSES:
            raise HTTPException(
                status_code=409,
                detail=f"job is {job['status']} and can no longer be edited")
        errors: list[str] = []
        chosen_trunk = None
        if str(trunk_id).isdigit():
            chosen_trunk = directory.get_trunk(int(trunk_id), conn=conn)
        if chosen_trunk is None:
            errors.append("Choose a trunk from the list.")
        new_trunk_id = int(trunk_id) if chosen_trunk else job["trunk_id"]
        date_value = job["effective_date"]
        date_text = str(effective_date).strip()
        if date_text:
            try:
                date_value = dates.to_iso(date_text)
            except ValueError:
                errors.append("effective date must be a valid date (e.g. 2026-11-14)")
        else:
            date_value = None
        cycle_value = job["billing_cycle"]
        cycle_text = str(billing_cycle).strip()
        if cycle_text:
            try:
                parse_billing_cycle(cycle_text)
                cycle_value = cycle_text
            except ValueError:
                errors.append("billing cycle must look like 12/6")
        confirmed = 1 if str(confirm_billing_cycle).strip().lower() in (
            "1", "on", "true", "yes") else 0
        if errors:
            return _render_understood(
                request, job_id, errors=errors, status_code=400,
                values={"trunk_id": trunk_id, "effective_date": effective_date,
                        "billing_cycle": billing_cycle,
                        "confirm_billing_cycle": confirmed})

        trunk_name = chosen_trunk["name"] if chosen_trunk else ""
        carrier_name = chosen_trunk.get("carrier_name") if chosen_trunk else None
        extracted = _extracted(job)
        if not extracted:
            extracted = [
                {"field": "carrier", "value": carrier_name or "", "source": "trunk_default",
                 "confidence": 0.9 if carrier_name else 0.0},
                {"field": "trunk", "value": trunk_name, "source": "operator",
                 "confidence": 1.0},
            ]
        fields_seen = set()
        for record in extracted:
            field = record.get("field")
            fields_seen.add(field)
            if field == "trunk":
                record.update(value=trunk_name, source="operator", confidence=1.0)
            elif field == "carrier" and carrier_name:
                record.update(value=carrier_name, source="trunk_default", confidence=0.9)
            elif field == "effective_date":
                record.update(value=date_value or "",
                              source="operator" if date_value else "missing",
                              confidence=1.0 if date_value else 0.0)
            elif field == "billing_cycle":
                record.update(value=cycle_value or "",
                              source="operator" if cycle_text else "missing",
                              confidence=1.0 if cycle_value else 0.0)
        if "effective_date" not in fields_seen:
            extracted.append({"field": "effective_date", "value": date_value or "",
                              "source": "operator" if date_value else "missing",
                              "confidence": 1.0 if date_value else 0.0})
        if "billing_cycle" not in fields_seen:
            extracted.append({"field": "billing_cycle", "value": cycle_value or "",
                              "source": "operator" if cycle_text else "missing",
                              "confidence": 1.0 if cycle_value else 0.0})

        updated = jobs.update_job_fields(
            job_id, conn=conn, trunk_id=new_trunk_id, effective_date=date_value,
            billing_cycle=cycle_value, billing_cycle_confirmed=confirmed,
            extracted_json=extracted)
        details = {"trunk_id": new_trunk_id, "effective_date": date_value,
                   "billing_cycle": cycle_value, "confirmed": bool(confirmed)}
        current = job["status"]
        files = jobs.list_files(job_id, conn=conn)
        dirty = _is_reprocess_needed(updated, files)
        notice = ("inputs_changed" if dirty else "inputs_unchanged") \
            if current == "ready_for_review" else "inputs_saved"
        jobs.log_event(job_id, "inputs_saved", actor=user,
                       details={**details, "reprocess_needed": dirty},
                       from_status=current, to_status=current, conn=conn)
    finally:
        conn.close()
    return _job_redirect(job_id, suffix="/understood", notice=notice)


@router.post("/jobs/{job_id}/process", response_class=HTMLResponse,
             dependencies=[Depends(csrf_protect)])
def job_process(request: Request, job_id: int) -> HTMLResponse:
    user = request.session.get("user") or "operator"
    conn = db.connect()
    try:
        job = _job_or_404(job_id, conn)
        current = job["status"]
        files = jobs.list_files(job_id, conn=conn)
        reprocess = _is_reprocess_needed(job, files)
        if current == "ready_for_review":
            if not reprocess:
                return _job_redirect(job_id, suffix="/understood",
                                     notice="inputs_nothing_to_process")
        elif current not in ("draft", "needs_input"):
            raise HTTPException(
                status_code=409,
                detail=f"job is {current} and cannot be processed")
        errors: list[str] = []
        trunk = (directory.get_trunk(job["trunk_id"], conn=conn)
                 if job.get("trunk_id") is not None else None)
        if trunk is None:
            errors.append("Choose a valid trunk before processing.")
        if job.get("effective_date"):
            try:
                dates.to_iso(str(job["effective_date"]))
            except ValueError:
                errors.append("effective date must be a valid date (e.g. 2026-11-14)")
        if job.get("billing_cycle"):
            try:
                parse_billing_cycle(str(job["billing_cycle"]))
            except ValueError:
                errors.append("billing cycle must look like 12/6")
        if errors:
            return _render_understood(request, job_id, errors=errors, status_code=400)
        action = "reprocess" if current == "ready_for_review" else "start_processing"
        jobs.transition(job_id, "received", action=action, actor=user,
                        details={"previous_status": current}, conn=conn)
    finally:
        conn.close()
    notice = "reprocess_started" if action == "reprocess" else "processing_started"
    return _job_redirect(job_id, suffix="/understood", notice=notice)


@router.post("/jobs/{job_id}/discard", response_class=HTMLResponse,
             dependencies=[Depends(csrf_protect)])
def job_discard(request: Request, job_id: int,
                confirm_discard: str = Form("")) -> HTMLResponse:
    conn = db.connect()
    try:
        job = _job_or_404(job_id, conn)
        if job["status"] != "draft":
            raise HTTPException(
                status_code=409,
                detail=f"job is {job['status']} and cannot be discarded")
        confirmed = str(confirm_discard or "").strip().lower() in (
            "1", "on", "true", "yes")
        if not confirmed:
            return _render_understood(
                request, job_id,
                errors=["Tick the confirmation box to discard this draft."],
                status_code=400)
        archive_root = Path(config.ARCHIVE_DIR).resolve()
        delete_paths: list[Path] = []
        for item in jobs.list_files(job_id, conn=conn):
            if item.get("role") != "original":
                continue
            raw = str(item["path"])
            path = Path(raw)
            try:
                path.resolve().relative_to(archive_root)
            except (OSError, ValueError):
                continue
            other = conn.execute(
                "SELECT 1 FROM job_files WHERE path=? AND job_id<>? LIMIT 1",
                (raw, job_id)).fetchone()
            if other is None:
                delete_paths.append(path)
        with conn:
            conn.execute("DELETE FROM job_events WHERE job_id=?", (job_id,))
            conn.execute("DELETE FROM settings WHERE key IN (?, ?)",
                         (f"job_progress:{job_id}", f"diff_progress:{job_id}"))
            conn.execute("DELETE FROM jobs WHERE id=?", (job_id,))
        for path in delete_paths:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
    finally:
        conn.close()
    return RedirectResponse("/queue?notice=draft_discarded", status_code=303)


@router.post("/jobs/{job_id}/approve", response_class=HTMLResponse,
             dependencies=[Depends(csrf_protect)])
async def job_approve(request: Request, job_id: int,
                      deck_type: str = Form("")) -> HTMLResponse:
    user = request.session.get("user") or "operator"
    form = await request.form()
    conn = db.connect()
    try:
        job = _job_or_404(job_id, conn)
        if job["status"] != "ready_for_review":
            raise HTTPException(
                status_code=409,
                detail=f"job is {job['status']} and cannot be approved")
        findings = jobs.list_findings(job_id, conn=conn)
        files = jobs.list_files(job_id, conn=conn)
        diff_summary = jobs.get_diff_summary(job_id, conn=conn)
        diff_progress = jobs.get_diff_progress(job_id, conn=conn)
        trunk = (directory.get_trunk(job["trunk_id"], conn=conn)
                 if job.get("trunk_id") is not None else None)
        deck_name = approvals.deck_name_for(job, trunk)
        reprocess_needed = _is_reprocess_needed(job, files)
        errors = approvals.checklist(
            job, findings, diff_summary, trunk=trunk, diff_progress=diff_progress,
            reprocess_needed=reprocess_needed)
        choice = str(deck_type or "").strip()
        if choice not in ("full", "delta"):
            errors.insert(0, "Choose a deck type (full replacement or delta).")
        warnings = [f for f in findings if f["severity"] == "warn"]
        acknowledged = [
            int(f["id"]) for f in warnings
            if str(form.get(f"ack_{f['id']}") or "").strip().lower()
            in ("1", "on", "true", "yes")
        ]
        missing = [f for f in warnings if int(f["id"]) not in acknowledged]
        if missing:
            errors.append(
                f"Acknowledge all {len(warnings)} warning(s) before approving "
                f"({len(missing)} remaining).")
        delta_warning = approvals.delta_full_warning(diff_summary)
        delta_ack = str(form.get("ack_delta_full") or "").strip().lower() in (
            "1", "on", "true", "yes")
        if delta_warning and not delta_ack:
            errors.append("Acknowledge the Full-vs-Delta warning before approving.")
        if errors:
            return _render_review(
                request, job_id, errors=errors, status_code=400,
                values={"deck_type": choice, "acknowledged": acknowledged,
                        "delta_ack": delta_ack})
        now = db.now_utc()
        jobs.update_job_fields(
            job_id, conn=conn, deck_type=choice, requested_deck_name=deck_name,
            approved_by=user, approved_at=now)
        jobs.mark_warnings_acknowledged(job_id, acknowledged, actor=user, now=now,
                                        conn=conn)
        jobs.transition(job_id, "approved", action="approved", actor=user,
                        details={"deck_type": choice, "deck_name": deck_name,
                                 "warnings_acknowledged": acknowledged,
                                 "delta_acknowledged": bool(delta_warning)},
                        conn=conn)
    finally:
        conn.close()
    return _job_redirect(job_id, notice="approved")


@router.post("/jobs/{job_id}/reject", response_class=HTMLResponse,
             dependencies=[Depends(csrf_protect)])
def job_reject(request: Request, job_id: int,
               reason: str = Form("")) -> HTMLResponse:
    user = request.session.get("user") or "operator"
    conn = db.connect()
    try:
        job = _job_or_404(job_id, conn)
        if job["status"] not in ("ready_for_review", "needs_input"):
            raise HTTPException(
                status_code=409,
                detail=f"job is {job['status']} and cannot be rejected")
        text = str(reason or "").strip()
        if not text:
            return _render_review(
                request, job_id,
                errors=["A reason is required to reject a job."], status_code=400,
                values={"reject_reason": text})
        jobs.transition(job_id, "failed", action="rejected", actor=user,
                        failure_reason=f"Rejected: {text}",
                        details={"reason": text}, conn=conn)
    finally:
        conn.close()
    notify.send("job_rejected", f"Job #{job_id} was rejected: {text}",
                job_id=job_id, details={"reason": text})
    return _job_redirect(job_id, notice="rejected")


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


@router.get("/jobs/{job_id}/mapping", response_class=HTMLResponse)
def job_mapping(request: Request, job_id: int) -> HTMLResponse:
    return render(request, "jobs/mapping.html", _mapping_context(job_id))


@router.get("/jobs/{job_id}/partial/mapping-preview", response_class=HTMLResponse)
def mapping_preview(request: Request, job_id: int) -> HTMLResponse:
    query = request.query_params
    column_map, transforms, errors = _parse_mapping(query)
    if errors:
        return render(request, "jobs/_mapping_preview.html",
                      {"preview_error": " ".join(errors)})
    headers, _, read_error = _source_preview(job_id)
    if read_error:
        return render(request, "jobs/_mapping_preview.html",
                      {"preview_error": read_error})
    job = jobs.get_job(job_id)
    base_cycle = str((job or {}).get("billing_cycle") or config.DEFAULT_BILLING_CYCLE)
    try:
        init, increment = parse_billing_cycle(base_cycle)
    except ValueError:
        init, increment = config.DEFAULT_INIT_DURATION, config.DEFAULT_INCREMENT
    try:
        frame = read_clean(Path(next(
            f["path"] for f in jobs.list_files(job_id) if f["role"] == "original")))
        converted = to_template(frame, {
            "column_map": column_map, "transforms": transforms,
            "default_init_duration": init, "default_increment": increment})
        rows = converted.head(5).astype("string").fillna("").values.tolist()
        columns = list(converted.columns)
    except Exception as exc:  # noqa: BLE001
        return render(request, "jobs/_mapping_preview.html",
                      {"preview_error": f"preview failed: {exc}"})
    return render(request, "jobs/_mapping_preview.html",
                  {"preview_columns": columns, "preview_rows": rows})


@router.post("/jobs/{job_id}/mapping", response_class=HTMLResponse,
             dependencies=[Depends(csrf_protect)])
async def job_mapping_save(request: Request, job_id: int) -> HTMLResponse:
    user = request.session.get("user") or "operator"
    form = await request.form()
    column_map, transforms, errors = _parse_mapping(form)
    conn = db.connect()
    try:
        job = _job_or_404(job_id, conn)
        if job["status"] not in EDITABLE_STATUSES:
            raise HTTPException(
                status_code=409,
                detail=f"job is {job['status']} and can no longer be edited")
        trunk = (directory.get_trunk(job["trunk_id"], conn=conn)
                 if job.get("trunk_id") is not None else None)
        carrier_id = trunk.get("carrier_id") if trunk else None
        headers, _, read_error = _source_preview(job_id)
        if read_error:
            errors.append(read_error)
        known = {learning.normalize_header(header) for header in headers}
        for target, source_name in column_map.items():
            if source_name and learning.normalize_header(source_name) not in known:
                errors.append(f"Unknown source column '{source_name}' for {target}.")
        remember = str(form.get("remember") or "").strip().lower() in (
            "1", "on", "true", "yes")
        if remember and carrier_id is None:
            errors.append("Mapping can only be remembered for a carrier-scoped trunk.")
        if errors:
            context = _mapping_context(
                job_id, errors=errors,
                values={"column_map": column_map, "transforms": transforms})
            return render(request, "jobs/mapping.html", context, status_code=400)
        profile_id = None
        if remember:
            profile_id = learning.save_profile(
                carrier_id=carrier_id, headers=headers, column_map=column_map,
                transforms=transforms, confirmed_by=user, source_job_id=job_id,
                conn=conn)
        new_map_json = json.dumps(column_map)
        new_transforms_json = json.dumps(transforms) if transforms else None
        updated = jobs.update_job_fields(
            job_id, conn=conn, column_map_json=new_map_json,
            transforms_json=new_transforms_json)
        details = {"remember": remember, "profile_id": profile_id,
                   "targets": {key: value for key, value in column_map.items() if value}}
        current = job["status"]
        files = jobs.list_files(job_id, conn=conn)
        dirty = _is_reprocess_needed(updated, files)
        notice = ("inputs_changed" if dirty else "inputs_unchanged") \
            if current == "ready_for_review" else "inputs_saved"
        jobs.log_event(job_id, "mapping_saved", actor=user,
                       details={**details, "reprocess_needed": dirty},
                       from_status=current, to_status=current, conn=conn)
    finally:
        conn.close()
    return _job_redirect(job_id, notice=notice)


@router.get("/jobs/{job_id}/partial/schedule-echo", response_class=HTMLResponse)
def schedule_echo(request: Request, job_id: int) -> HTMLResponse:
    conn = db.connect()
    try:
        _job_or_404(job_id, conn)
    finally:
        conn.close()
    text, moment = _schedule_echo(request.query_params.get("activate_date", ""),
                                  request.query_params.get("activate_time", ""))
    return render(request, "jobs/_schedule_echo.html",
                  {"echo_text": text, "echo_ok": moment is not None})


@router.post("/jobs/{job_id}/schedule", response_class=HTMLResponse,
             dependencies=[Depends(csrf_protect)])
def job_schedule(request: Request, job_id: int, activate_date: str = Form(""),
                 activate_time: str = Form(""),
                 replace_existing: str = Form("")) -> HTMLResponse:
    user = request.session.get("user") or "operator"
    conn = db.connect()
    try:
        job = _job_or_404(job_id, conn)
        if job["status"] not in ("uploaded", "scheduled"):
            raise HTTPException(
                status_code=409,
                detail=f"job is {job['status']} and cannot be scheduled")
        trunk = (directory.get_trunk(job["trunk_id"], conn=conn)
                 if job.get("trunk_id") is not None else None)
        if job.get("switch_deck_id") is None or trunk is None:
            raise HTTPException(status_code=409,
                                detail="job has no uploaded deck/trunk to schedule")
        replace = str(replace_existing).strip().lower() in ("1", "on", "true", "yes")
        schedule_values = {"activate_date": activate_date, "activate_time": activate_time,
                           "replace_existing": replace}
        try:
            moment = _parse_schedule(activate_date, activate_time)
        except ValueError as exc:
            return _render_schedule_page(request, job_id, errors=[str(exc)],
                                         status_code=400, values=schedule_values)
        now_moment = dt.datetime.now(dt.timezone.utc)
        if moment < now_moment + dt.timedelta(minutes=2):
            return _render_schedule_page(
                request, job_id,
                errors=["activation time must be at least 2 minutes in the future (UTC)"],
                status_code=400, values=schedule_values)
        run_at = moment.strftime(config.UTC_FORMAT)
        deck_name = (job.get("requested_deck_name")
                     or approvals.deck_name_for(job, trunk) or "")
        try:
            assignment_id, cancelled = assignments.schedule_job(
                job_id=job_id, deck_id=int(job["switch_deck_id"]),
                deck_name=deck_name, trunk_id=int(trunk["id"]),
                trunk_name=trunk["name"], run_at=run_at, replace=replace,
                now=now_moment.strftime(config.UTC_FORMAT))
        except ValueError as exc:
            return _render_schedule_page(request, job_id, errors=[str(exc)],
                                         status_code=400, values=schedule_values)
        for row in cancelled:
            old_job_id = row.get("job_id")
            if old_job_id and int(old_job_id) != job_id:
                old = jobs.get_job(int(old_job_id), conn=conn)
                if old and old["status"] == "scheduled":
                    jobs.transition(int(old_job_id), "uploaded",
                                    action="schedule_replaced", actor=user,
                                    details={"replaced_by_job": job_id}, conn=conn)
        if job["status"] == "uploaded":
            jobs.transition(
                job_id, "scheduled", action="scheduled", actor=user,
                details={"assignment_id": assignment_id, "run_at": run_at}, conn=conn)
        else:
            jobs.log_event(job_id, "schedule_replaced", actor=user,
                           details={"assignment_id": assignment_id, "run_at": run_at},
                           from_status="scheduled", to_status="scheduled", conn=conn)
    finally:
        conn.close()
    return _job_redirect(job_id, suffix="/schedule", notice="scheduled")


@router.post("/jobs/{job_id}/schedule/cancel",
             dependencies=[Depends(csrf_protect)])
def job_schedule_cancel(request: Request, job_id: int) -> RedirectResponse:
    user = request.session.get("user") or "operator"
    conn = db.connect()
    try:
        job = _job_or_404(job_id, conn)
        if job["status"] != "scheduled":
            raise HTTPException(
                status_code=409,
                detail=f"job is {job['status']} and has no pending schedule")
        rows = [row for row in assignments.list_all()
                if row.get("job_id") == job_id
                and row["status"] == assignments.PENDING]
        if not rows:
            raise HTTPException(status_code=409,
                                detail="no pending schedule for this job")
        target = max(rows, key=lambda row: row["id"])
        if not assignments.cancel(int(target["id"])):
            raise HTTPException(status_code=409,
                                detail="the schedule is already running or finished")
        jobs.transition(job_id, "uploaded", action="schedule_cancelled", actor=user,
                        details={"assignment_id": int(target["id"])}, conn=conn)
    finally:
        conn.close()
    return _job_redirect(job_id, notice="schedule_cancelled")


@router.post("/jobs/{job_id}/rollback", response_class=HTMLResponse,
             dependencies=[Depends(csrf_protect)])
def job_rollback(request: Request, job_id: int, reason: str = Form(""),
                 confirm: str = Form("")) -> HTMLResponse:
    user = request.session.get("user") or "operator"
    conn = db.connect()
    try:
        job = _job_or_404(job_id, conn)
        if job["status"] != "active":
            raise HTTPException(
                status_code=409,
                detail=f"job is {job['status']} and cannot be rolled back")
        existing = [
            row for row in commands.list_all()
            if row["kind"] == "rollback" and row.get("job_id") == job_id
            and row["status"] in (commands.PENDING, commands.RUNNING)]
        if existing:
            raise HTTPException(status_code=409,
                                detail="a rollback is already requested for this job")
        errors: list[str] = []
        text = str(reason or "").strip()
        if not text:
            errors.append("A reason is required for rollback.")
        if str(confirm or "").strip() != "ROLLBACK":
            errors.append("Type ROLLBACK to confirm.")
        if errors:
            return _render_rollback_page(
                request, job_id, errors=errors, status_code=400,
                values={"rollback_reason": reason, "rollback_confirm": confirm})
        commands.enqueue("rollback", job_id=job_id,
                         payload={"job_id": job_id, "reason": text},
                         requested_by=user)
    finally:
        conn.close()
    return _job_redirect(job_id, notice="rollback_requested")


@router.get("/jobs/{job_id}/preview", response_class=HTMLResponse)
def job_preview(request: Request, job_id: int) -> HTMLResponse:
    context = _context(job_id, active_tab="preview")
    job = context["job"]
    files = context["files"]
    converted = [f for f in files if f["role"] == "converted"]
    file_param = request.query_params.get("file_id", "")
    selected = next((f for f in converted if str(f["id"]) == file_param), None)
    if selected is None and converted:
        selected = converted[0]
    page_raw = request.query_params.get("page", "1")
    page = int(page_raw) if page_raw.isdigit() and int(page_raw) > 0 else 1
    row_raw = request.query_params.get("row", "")
    if row_raw.isdigit() and "page" not in request.query_params:
        page = int(row_raw) // preview.DEFAULT_PAGE_SIZE + 1
    preview_data = None
    if selected and Path(selected["path"]).is_file():
        hint = job.get("converted_row_count") if len(converted) == 1 else None
        preview_data = preview.read_page(selected["path"], page=page,
                                         page_size=preview.DEFAULT_PAGE_SIZE,
                                         total_hint=hint)
        if preview_data["pages"] and page > preview_data["pages"]:
            preview_data = preview.read_page(selected["path"],
                                             page=preview_data["pages"],
                                             page_size=preview.DEFAULT_PAGE_SIZE,
                                             total_hint=hint)
    context.update({
        "converted": converted, "selected": selected, "preview": preview_data,
        "file_names": {f["id"]: (f["original_name"] or Path(f["path"]).name)
                       for f in files},
    })
    return render(request, "jobs/preview.html", context)


@router.get("/jobs/{job_id}/files", response_class=HTMLResponse)
def job_files(request: Request, job_id: int) -> HTMLResponse:
    ctx = _context(job_id, active_tab="files")
    return render(request, "jobs/files.html", ctx)


@router.get("/jobs/{job_id}/files/{file_id}")
def job_file_download(request: Request, job_id: int, file_id: int) -> Response:
    conn = db.connect()
    try:
        _job_or_404(job_id, conn)
        files = jobs.list_files(job_id, conn=conn)
    finally:
        conn.close()
    target = next((f for f in files if f["id"] == file_id), None)
    if target is None:
        raise HTTPException(status_code=404, detail="File not found")
    path = Path(target["path"])
    if not path.is_file():
        raise HTTPException(status_code=404, detail="File is missing on disk")
    filename = target.get("original_name") or path.name
    headers = {"Content-Disposition": _attachment_disposition(filename)}
    if path.suffix.lower() == ".csv":
        raw = path.read_bytes()
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("latin-1")
        return Response(content=csvsafe.sanitize_csv_text(text),
                        media_type="text/csv; charset=utf-8", headers=headers)
    return FileResponse(path, media_type="application/octet-stream", headers=headers)


@router.get("/jobs/{job_id}/diff", response_class=HTMLResponse)
def job_diff(request: Request, job_id: int) -> HTMLResponse:
    context = _context(job_id, active_tab="diff")
    job = context["job"]
    summary = context["diff_summary"]
    diff_progress = context["diff_progress"]
    conn = db.connect()
    try:
        change = request.query_params.get("change", "all").strip().lower()
        if change not in {key for key, _ in DIFF_CHANGES}:
            change = "all"
        q = request.query_params.get("q", "").strip()
        sort = request.query_params.get("sort", "prefix").strip().lower()
        if sort not in ("prefix", "pct"):
            sort = "prefix"
        order = request.query_params.get("order", "asc").strip().lower()
        if order not in ("asc", "desc"):
            order = "asc"
        page_raw = request.query_params.get("page", "1")
        page = int(page_raw) if page_raw.isdigit() and int(page_raw) > 0 else 1
        rows: list[dict] = []
        total = 0
        pages = 1
        unavailable = False
        delta_warning = None
        if summary and not summary["counts"].get("unavailable"):
            rows, total = jobs.query_diff_rows(
                job_id, change=None if change == "all" else change, q=q,
                sort=sort, order=order, page=page, page_size=DIFF_PAGE_SIZE, conn=conn)
            pages = max(1, math.ceil(total / DIFF_PAGE_SIZE)) if total else 1
            counts = summary["counts"]
            active_count = int(counts.get("active_prefix_count") or 0)
            prefix_count = int(counts.get("prefix_count") or 0)
            if active_count > 0 and prefix_count < config.PREFIX_COUNT_FULL_WARN * active_count:
                delta_warning = {
                    "prefix_count": prefix_count,
                    "active_prefix_count": active_count,
                    "ratio": prefix_count / active_count,
                    "threshold": config.PREFIX_COUNT_FULL_WARN,
                }
        elif summary:
            unavailable = True
    finally:
        conn.close()

    def _url(**overrides) -> str:
        state = {"change": change, "q": q, "sort": sort, "order": order, "page": page}
        state.update(overrides)
        pairs: list[tuple[str, str]] = []
        if state.get("change") and state["change"] != "all":
            pairs.append(("change", str(state["change"])))
        if state.get("q"):
            pairs.append(("q", str(state["q"])))
        if state.get("sort"):
            pairs.append(("sort", str(state["sort"])))
        if state.get("order"):
            pairs.append(("order", str(state["order"])))
        try:
            page_value = int(state.get("page") or 1)
        except (TypeError, ValueError):
            page_value = 1
        if page_value > 1:
            pairs.append(("page", str(page_value)))
        query = urlencode(pairs)
        return f"/jobs/{job_id}/diff" + (f"?{query}" if query else "")

    prefix_order = "desc" if sort == "prefix" and order == "asc" else "asc"
    pct_order = "desc" if sort == "pct" and order == "asc" else "asc"
    chip_links = [{"key": key, "label": label,
                   "href": _url(change=key, page=1),
                   "active": key == change} for key, label in DIFF_CHANGES]
    context.update({
        "summary": summary,
        "editable": job["status"] in EDITABLE_STATUSES,
        "notice": _notice_text(request.query_params.get("notice")),
        "unavailable": unavailable, "rows": rows, "total": total, "page": page,
        "pages": pages, "change": change, "q": q, "sort": sort, "order": order,
        "counts": summary["counts"] if summary else {},
        "avg": summary.get("avg_change_pct") if summary else None,
        "billing_terms_changed": summary.get("billing_terms_changed") if summary else 0,
        "delta_warning": delta_warning, "chip_links": chip_links,
        "prefix_href": _url(sort="prefix", order=prefix_order, page=1),
        "pct_href": _url(sort="pct", order=pct_order, page=1),
        "prev_href": _url(page=page - 1) if page > 1 else None,
        "next_href": _url(page=page + 1) if page < pages else None,
    })
    return render(request, "jobs/diff.html", context)


@router.post("/jobs/{job_id}/diff/retry", dependencies=[Depends(csrf_protect)])
def job_diff_retry(request: Request, job_id: int) -> RedirectResponse:
    """Clear a failed/unavailable diff so the worker recomputes it without reconverting."""
    user = request.session.get("user") or "operator"
    conn = db.connect()
    try:
        job = _job_or_404(job_id, conn)
        if job["status"] != "ready_for_review":
            raise HTTPException(
                status_code=409,
                detail=f"job is {job['status']} and cannot recompute its diff")
        converted = [f for f in jobs.list_files(job_id, conn=conn)
                     if f["role"] == "converted"]
        if not converted:
            raise HTTPException(status_code=409,
                                detail="this job has no converted deck to diff")
        prior = jobs.get_diff_summary(job_id, conn=conn)
        counts = (prior or {}).get("counts") or {}
        details = {"previous_error": counts.get("error"),
                   "attempts": counts.get("attempts")}
        jobs.clear_diff(job_id, conn=conn)
        jobs.log_event(job_id, "diff_retry", actor=user, details=details,
                       from_status=job["status"], to_status=job["status"], conn=conn)
    finally:
        conn.close()
    return _job_redirect(job_id, suffix="/diff", notice="diff_retry")


@router.get("/jobs/{job_id}/diff.csv")
def job_diff_csv(request: Request, job_id: int) -> Response:
    conn = db.connect()
    try:
        _job_or_404(job_id, conn)
        rows = jobs.list_diff_rows(job_id, conn=conn)
    finally:
        conn.close()
    columns = ("prefix", "change", "old_inter", "new_inter", "old_intra", "new_intra",
               "old_indet", "new_indet", "pct_inter")
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(columns)
    for row in rows:
        writer.writerow([csvsafe.safe_cell(row.get(column)) for column in columns])
    return Response(
        content=out.getvalue(), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition":
                 _attachment_disposition(f"job-{job_id}-diff.csv")})


@router.get("/jobs/{job_id}/history", response_class=HTMLResponse)
def job_history(request: Request, job_id: int) -> HTMLResponse:
    ctx = _context(job_id, active_tab="history")
    return render(request, "jobs/history.html", ctx)


@router.get("/jobs/{job_id}/partial/status", response_class=HTMLResponse)
def job_status_partial(request: Request, job_id: int) -> HTMLResponse:
    ctx = _status_context(job_id)
    job = ctx["job"]
    previous_state = request.query_params.get("diff_state", "")
    page_status = request.query_params.get("page_status", "")
    status_changed = bool(page_status and page_status != job["status"])
    diff_finished = (job["status"] == "ready_for_review" and not
                     ctx["diff_pending"] and previous_state in ("queued", "running"))
    if status_changed or diff_finished:
        full = _context(job_id, active_tab="understood")
        full["oob_actions"] = True
        ctx = full
    response = render(request, "jobs/_status.html", ctx)
    tab = request.query_params.get("tab", "")
    if (status_changed or diff_finished) and tab and tab != "understood":
        response.headers["HX-Trigger"] = '{"taskContentChanged": true}'
    return response


@router.post("/jobs/{job_id}/retry", dependencies=[Depends(csrf_protect)])
def job_retry(request: Request, job_id: int) -> RedirectResponse:
    user = request.session.get("user") or "operator"
    conn = db.connect()
    try:
        job = _job_or_404(job_id, conn)
        if job["status"] not in ("failed", "needs_input"):
            raise HTTPException(status_code=409,
                                detail=f"job is {job['status']} and cannot be retried")
        jobs.transition(job_id, "received", action="retry", actor=user, conn=conn)
    finally:
        conn.close()
    return _job_redirect(job_id, suffix="/understood", notice="retry_queued")


def _attachment_disposition(filename: str) -> str:
    clean = str(filename).replace('"', "").replace("\r", "").replace("\n", "") or "file"
    ascii_name = clean.encode("ascii", "ignore").decode("ascii") or "file"
    return f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{quote(clean)}'
