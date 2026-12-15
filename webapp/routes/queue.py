"""Queue screen: filtered, attention-ordered, paginated job list with HTMX polling."""
from __future__ import annotations

import math
from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

import directory
import jobs
from webapp.deps import render

router = APIRouter()
PAGE_SIZE = 100


def _filters(request: Request):
    statuses = [s for s in request.query_params.getlist("status") if s in jobs.STATUSES]
    trunk_raw = request.query_params.get("trunk", "").strip()
    trunk_id = int(trunk_raw) if trunk_raw.isdigit() else None
    q = request.query_params.get("q", "").strip()
    return statuses, trunk_id, q


def _parse_page(request: Request) -> int:
    raw = request.query_params.get("page", "1")
    return int(raw) if raw.isdigit() and int(raw) > 0 else 1


def _base_query(statuses, trunk_id, q) -> str:
    pairs: list[tuple[str, str]] = [("status", s) for s in statuses]
    if trunk_id is not None:
        pairs.append(("trunk", str(trunk_id)))
    if q:
        pairs.append(("q", q))
    return urlencode(pairs)


def _context(request: Request) -> dict:
    statuses, trunk_id, q = _filters(request)
    page = _parse_page(request)
    rows, total = jobs.queue_jobs(statuses=statuses, trunk_id=trunk_id, q=q,
                                  page=page, page_size=PAGE_SIZE)
    pages = max(1, math.ceil(total / PAGE_SIZE)) if total else 1
    base = _base_query(statuses, trunk_id, q)
    return {
        "rows": rows,
        "total": total,
        "page": page,
        "pages": pages,
        "base_query": base,
        "statuses": statuses,
        "trunk_id": trunk_id,
        "q": q,
        "trunks": directory.list_trunks(),
        "status_options": jobs.STATUSES,
        "rows_url": "/queue/partial/rows" + (f"?{base}" if base else ""),
    }


@router.get("/queue", response_class=HTMLResponse)
def queue_page(request: Request) -> HTMLResponse:
    return render(request, "queue/list.html", _context(request))


@router.get("/queue/partial/rows", response_class=HTMLResponse)
def queue_rows(request: Request) -> HTMLResponse:
    return render(request, "queue/_rows.html", _context(request))
