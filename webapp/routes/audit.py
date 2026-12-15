"""Audit page: filterable, paginated job_events view (DASHBOARD_PLAN D6)."""
from __future__ import annotations

import datetime as dt
import math
from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

import dates
import jobs
from webapp.deps import render

router = APIRouter()
AUDIT_PAGE_SIZE = 100


@router.get("/audit", response_class=HTMLResponse)
def audit_page(request: Request) -> HTMLResponse:
    params = request.query_params
    job_raw = params.get("job", "").strip()
    job_id = int(job_raw) if job_raw.isdigit() else None
    actor = params.get("actor", "").strip()
    action = params.get("action", "").strip()
    date_from = params.get("date_from", "").strip()
    date_to = params.get("date_to", "").strip()
    page_raw = params.get("page", "1")
    page = int(page_raw) if page_raw.isdigit() and int(page_raw) > 0 else 1
    errors: list[str] = []
    ts_from = ts_to = None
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
    rows: list[dict] = []
    total = 0
    pages = 1
    if not errors:
        rows, total = jobs.query_events(
            job_id=job_id, actor=actor or None, action=action or None,
            ts_from=ts_from, ts_to=ts_to, page=page, page_size=AUDIT_PAGE_SIZE)
        pages = max(1, math.ceil(total / AUDIT_PAGE_SIZE)) if total else 1
    pairs: list[tuple[str, str]] = []
    if job_id is not None:
        pairs.append(("job", str(job_id)))
    if actor:
        pairs.append(("actor", actor))
    if action:
        pairs.append(("action", action))
    if date_from:
        pairs.append(("date_from", date_from))
    if date_to:
        pairs.append(("date_to", date_to))
    return render(request, "audit/list.html", {
        "rows": rows, "total": total, "page": page, "pages": pages,
        "base_query": urlencode(pairs), "job_id": job_id, "actor": actor,
        "action": action, "date_from": date_from, "date_to": date_to,
        "errors": errors,
    })
