"""Job detail route helpers, task pages and actions."""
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

from webapp.routes.job_context import (
    _attachment_disposition, _context, _extracted, _is_reprocess_needed, _job_or_404,
    _job_redirect, _mapping_context, _parse_mapping, _parse_schedule, _render_review,
    _render_rollback_page, _render_schedule_page, _render_understood, _schedule_echo,
    _source_preview, _status_context, _steps, DIFF_CHANGES, DIFF_PAGE_SIZE,
    EDITABLE_STATUSES, NOTICES,
)

router = APIRouter()

@router.post("/jobs/{job_id}/understood", response_class=HTMLResponse,
             dependencies=[Depends(csrf_protect)])
def job_understood_save(
    request: Request,
    job_id: int,
    trunk_id: str = Form(""),
    effective_date: str = Form(""),
    billing_cycle: str = Form(""),
    confirm_billing_cycle: str = Form(""),
    merge_files: str = Form(""),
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
        merge_flag = 1 if str(merge_files).strip().lower() in (
            "1", "on", "true", "yes") else 0
        if errors:
            return _render_understood(
                request, job_id, errors=errors, status_code=400,
                values={"trunk_id": trunk_id, "effective_date": effective_date,
                        "billing_cycle": billing_cycle,
                        "confirm_billing_cycle": confirmed,
                        "merge_files": merge_flag})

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
            merge_files=merge_flag, extracted_json=extracted)
        details = {"trunk_id": new_trunk_id, "effective_date": date_value,
                   "billing_cycle": cycle_value, "confirmed": bool(confirmed),
                   "merge_files": bool(merge_flag)}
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

