"""Job detail, tabs, status polling, downloads and retry (DASHBOARD_PLAN D2)."""
from __future__ import annotations

import csv
import io
import json
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import (FileResponse, HTMLResponse, RedirectResponse,
                               Response)

import dates
import db
import directory
import jobs
import preview
from domain import parse_billing_cycle
from webapp.deps import csrf_protect, render

router = APIRouter()

STOP_POLLING = {"ready_for_review", "needs_input", "scheduled", "active", "failed",
                "rolled_back"}
EDITABLE_STATUSES = {"received", "needs_input", "ready_for_review", "failed"}
STEP_LABELS = ("Received", "Understood", "Converted", "Validated", "Reviewed", "Approved",
               "Deck created", "Uploaded & verified", "Scheduled", "Activated & verified")


def _job_or_404(job_id: int, conn) -> dict:
    job = jobs.get_job(job_id, conn=conn)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    return job


def _extracted(job: dict) -> list[dict]:
    try:
        data = json.loads(job.get("extracted_json") or "[]")
    except ValueError:
        return []
    return data if isinstance(data, list) else []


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


def _context(job_id: int, *, errors=None, active_tab: str = "understood") -> dict:
    conn = db.connect()
    try:
        job = _job_or_404(job_id, conn)
        files = jobs.list_files(job_id, conn=conn)
        findings = jobs.list_findings(job_id, conn=conn)
        events = jobs.events_for(job_id, conn=conn)
        trunk = (directory.get_trunk(job["trunk_id"], conn=conn)
                 if job.get("trunk_id") is not None else None)
        trunks = directory.list_trunks(conn=conn)
    finally:
        conn.close()
    return {
        "job": job, "files": files, "findings": findings, "events": events,
        "trunk": trunk, "trunks": trunks, "extracted": _extracted(job),
        "steps": _steps(job, files), "active_tab": active_tab,
        "retryable": job["status"] == "failed", "errors": errors or [],
    }


def _render_understood(request: Request, job_id: int, *, errors=None,
                       status_code: int = 200) -> HTMLResponse:
    ctx = _context(job_id, errors=errors, active_tab="understood")
    return render(request, "jobs/understood.html", ctx, status_code=status_code)


@router.get("/jobs/{job_id}", response_class=HTMLResponse)
def job_detail(request: Request, job_id: int) -> HTMLResponse:
    return _render_understood(request, job_id)


@router.get("/jobs/{job_id}/understood", response_class=HTMLResponse)
def job_understood(request: Request, job_id: int) -> HTMLResponse:
    return _render_understood(request, job_id)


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
            return _render_understood(request, job_id, errors=errors, status_code=400)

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

        jobs.update_job_fields(
            job_id, conn=conn, trunk_id=new_trunk_id, effective_date=date_value,
            billing_cycle=cycle_value, billing_cycle_confirmed=confirmed,
            extracted_json=extracted)
        details = {"trunk_id": new_trunk_id, "effective_date": date_value,
                   "billing_cycle": cycle_value, "confirmed": bool(confirmed)}
        current = job["status"]
        if "received" in jobs.ALLOWED_TRANSITIONS.get(current, frozenset()):
            jobs.transition(job_id, "received", action="understood_saved", actor=user,
                            details=details, conn=conn)
        else:
            jobs.log_event(job_id, "understood_saved", actor=user, details=details,
                           from_status=current, to_status=current, conn=conn)
    finally:
        conn.close()
    return RedirectResponse(f"/jobs/{job_id}/understood", status_code=303)


@router.get("/jobs/{job_id}/preview", response_class=HTMLResponse)
def job_preview(request: Request, job_id: int) -> HTMLResponse:
    conn = db.connect()
    try:
        job = _job_or_404(job_id, conn)
        files = jobs.list_files(job_id, conn=conn)
        findings = jobs.list_findings(job_id, conn=conn)
        trunk = (directory.get_trunk(job["trunk_id"], conn=conn)
                 if job.get("trunk_id") is not None else None)
    finally:
        conn.close()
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
    return render(request, "jobs/preview.html", {
        "job": job, "files": files, "findings": findings, "trunk": trunk,
        "converted": converted, "selected": selected, "preview": preview_data,
        "file_names": {f["id"]: (f["original_name"] or Path(f["path"]).name)
                       for f in files},
        "steps": _steps(job, files), "active_tab": "preview",
        "retryable": job["status"] == "failed", "errors": [],
    })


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
        return Response(content=_sanitize_csv_text(text),
                        media_type="text/csv; charset=utf-8", headers=headers)
    return FileResponse(path, media_type="application/octet-stream", headers=headers)


@router.get("/jobs/{job_id}/history", response_class=HTMLResponse)
def job_history(request: Request, job_id: int) -> HTMLResponse:
    ctx = _context(job_id, active_tab="history")
    return render(request, "jobs/history.html", ctx)


@router.get("/jobs/{job_id}/partial/status")
def job_status_partial(request: Request, job_id: int) -> Response:
    ctx = _context(job_id, active_tab="understood")
    response = render(request, "jobs/_status.html", ctx)
    if ctx["job"]["status"] in STOP_POLLING:
        response.status_code = 286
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
    return RedirectResponse(f"/jobs/{job_id}/understood", status_code=303)


def _attachment_disposition(filename: str) -> str:
    clean = str(filename).replace('"', "").replace("\r", "").replace("\n", "") or "file"
    ascii_name = clean.encode("ascii", "ignore").decode("ascii") or "file"
    return f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{quote(clean)}'


def _sanitize_csv_text(text: str) -> str:
    """Neutralise spreadsheet formula cells on every CSV download."""
    reader = csv.reader(io.StringIO(text))
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    for row in reader:
        writer.writerow([_safe_cell(cell) for cell in row])
    return out.getvalue()


def _safe_cell(value: str) -> str:
    if value[:1] in ("=", "+", "-", "@"):
        try:
            Decimal(value)
        except (InvalidOperation, ValueError):
            return "'" + value
    return value
