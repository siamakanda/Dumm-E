"""Audit page: job events + append-only admin audit, filters, pagination and CSV export."""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import math
from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, Response

import admin_audit
import csvsafe
import dates
import jobs
import web_log
from webapp.deps import render

router = APIRouter()
AUDIT_PAGE_SIZE = 100


def _date_bounds(params) -> tuple[str | None, str | None, list[str]]:
    errors: list[str] = []
    ts_from = ts_to = None
    date_from = params.get("date_from", "").strip()
    date_to = params.get("date_to", "").strip()
    if date_from:
        day = dates.to_date(date_from)
        if day is None:
            errors.append("From must be a valid date (YYYY-MM-DD).")
        else:
            ts_from = f"{day.isoformat()}T00:00:00Z"
    if date_to:
        day = dates.to_date(date_to)
        if day is None:
            errors.append("To must be a valid date (YYYY-MM-DD).")
        else:
            ts_to = f"{(day + dt.timedelta(days=1)).isoformat()}T00:00:00Z"
    if ts_from and ts_to and ts_from >= ts_to:
        errors.append("To must not be before From.")
    return ts_from, ts_to, errors


def _parse_page(params) -> int:
    raw = params.get("page", "1")
    return int(raw) if raw.isdigit() and int(raw) > 0 else 1


def _admin_filtered(params, *, ts_from=None, ts_to=None) -> list[dict]:
    job_raw = params.get("job", "").strip()
    job_id = int(job_raw) if job_raw.isdigit() else None
    actor = params.get("actor", "").strip().lower()
    event = params.get("event", "").strip().lower()
    q = params.get("q", "").strip().lower()
    rows: list[dict] = []
    for record in admin_audit.records():
        ts = str(record.get("ts") or "")
        if ts_from and ts < ts_from:
            continue
        if ts_to and ts >= ts_to:
            continue
        if actor and actor not in str(record.get("actor") or "").lower():
            continue
        if event and event not in str(record.get("event") or "").lower():
            continue
        if job_id is not None:
            ids: list[int] = []
            for value in (record.get("job_id"),
                          record.get("target_id") if record.get("target_type") == "job" else None):
                try:
                    ids.append(int(value))
                except (TypeError, ValueError):
                    pass
            if job_id not in ids:
                continue
        if q and q not in json.dumps(record, ensure_ascii=False, default=str).lower():
            continue
        item = dict(record)
        item["details_text"] = (json.dumps(item.get("details"), ensure_ascii=False)
                                if item.get("details") else "")
        rows.append(item)
    rows.reverse()                                  # newest first
    return rows


def _web_filtered(params, *, ts_from=None, ts_to=None) -> list[dict]:
    actor = params.get("actor", "").strip().lower()
    event = params.get("event", "").strip().lower()
    q = params.get("q", "").strip().lower()
    rows: list[dict] = []
    for record in web_log.records(include_rotated=True):
        ts = str(record.get("ts") or "")
        if ts_from and ts < ts_from:
            continue
        if ts_to and ts >= ts_to:
            continue
        if actor and actor not in str(record.get("actor") or "").lower():
            continue
        if event and event not in str(record.get("event") or "").lower():
            continue
        if q and q not in json.dumps(record, ensure_ascii=False, default=str).lower():
            continue
        rows.append(dict(record))
    rows.reverse()
    return rows


@router.get("/audit", response_class=HTMLResponse)
def audit_page(request: Request) -> HTMLResponse:
    params = request.query_params
    view = params.get("view", "jobs").strip().lower()
    if view not in ("jobs", "admin", "security"):
        view = "jobs"
    job_raw = params.get("job", "").strip()
    job_id = int(job_raw) if job_raw.isdigit() else None
    actor = params.get("actor", "").strip()
    action = params.get("action", "").strip()
    event = params.get("event", "").strip()
    q = params.get("q", "").strip()
    date_from = params.get("date_from", "").strip()
    date_to = params.get("date_to", "").strip()
    page = _parse_page(params)
    ts_from, ts_to, errors = _date_bounds(params)
    rows: list[dict] = []
    total = 0
    pages = 1
    if not errors:
        if view == "admin":
            filtered = _admin_filtered(params, ts_from=ts_from, ts_to=ts_to)
            total = len(filtered)
            pages = max(1, math.ceil(total / AUDIT_PAGE_SIZE)) if total else 1
            start = (page - 1) * AUDIT_PAGE_SIZE
            rows = filtered[start:start + AUDIT_PAGE_SIZE]
        elif view == "security":
            filtered = _web_filtered(params, ts_from=ts_from, ts_to=ts_to)
            total = len(filtered)
            pages = max(1, math.ceil(total / AUDIT_PAGE_SIZE)) if total else 1
            start = (page - 1) * AUDIT_PAGE_SIZE
            rows = filtered[start:start + AUDIT_PAGE_SIZE]
        else:
            rows, total = jobs.query_events(
                job_id=job_id, actor=actor or None, action=action or None,
                ts_from=ts_from, ts_to=ts_to, page=page, page_size=AUDIT_PAGE_SIZE)
            pages = max(1, math.ceil(total / AUDIT_PAGE_SIZE)) if total else 1
    pairs: list[tuple[str, str]] = []
    if view in ("admin", "security"):
        pairs.append(("view", view))
    if job_id is not None:
        pairs.append(("job", str(job_id)))
    if actor:
        pairs.append(("actor", actor))
    if action and view == "jobs":
        pairs.append(("action", action))
    if event and view in ("admin", "security"):
        pairs.append(("event", event))
    if q and view in ("admin", "security"):
        pairs.append(("q", q))
    if date_from:
        pairs.append(("date_from", date_from))
    if date_to:
        pairs.append(("date_to", date_to))
    base_query = urlencode(pairs)
    export_url = ""
    if view == "admin":
        export_url = "/audit/admin.csv" + (f"?{base_query}" if base_query else "")
    elif view == "security":
        export_url = "/audit/security.csv" + (f"?{base_query}" if base_query else "")
    return render(request, "audit/list.html", {
        "view": view, "rows": rows, "total": total, "page": page, "pages": pages,
        "base_query": base_query, "export_url": export_url,
        "job_id": job_id, "actor": actor, "action": action, "event": event, "q": q,
        "date_from": date_from, "date_to": date_to, "errors": errors,
    })


@router.get("/audit/admin.csv")
def audit_admin_csv(request: Request) -> Response:
    params = request.query_params
    ts_from, ts_to, _errors = _date_bounds(params)
    rows = _admin_filtered(params, ts_from=ts_from, ts_to=ts_to)
    columns = ("ts", "event", "actor", "target_type", "target_id", "job_id", "details_text")
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(columns)
    for row in rows:
        writer.writerow([csvsafe.safe_cell(row.get(column)) for column in columns])
    return Response(
        content=out.getvalue(), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="admin-audit.csv"'})


@router.get("/audit/security.csv")
def audit_security_csv(request: Request) -> Response:
    params = request.query_params
    ts_from, ts_to, _errors = _date_bounds(params)
    rows = _web_filtered(params, ts_from=ts_from, ts_to=ts_to)
    columns = ("ts", "level", "event", "actor", "ip", "method", "path", "status",
               "request_id", "message", "error")
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(columns)
    for row in rows:
        writer.writerow([csvsafe.safe_cell(row.get(column)) for column in columns])
    return Response(
        content=out.getvalue(), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="security-events.csv"'})
