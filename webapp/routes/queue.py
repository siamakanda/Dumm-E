"""Dashboard screen: filtered, attention-ordered, paginated task list with HTMX polling."""
from __future__ import annotations

import math
from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

import assignments
import directory
import domain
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


def _parse_sort(request: Request) -> str:
    raw = request.query_params.get("sort", "newest").strip().lower()
    return raw if raw in jobs.QUEUE_SORTS else "newest"


def _base_query(statuses, trunk_id, q, sort: str = "newest",
                archived: bool = False) -> str:
    pairs: list[tuple[str, str]] = [("status", s) for s in statuses]
    if trunk_id is not None:
        pairs.append(("trunk", str(trunk_id)))
    if q:
        pairs.append(("q", q))
    if sort != "newest":
        pairs.append(("sort", sort))
    if archived:
        pairs.append(("archived", "1"))
    return urlencode(pairs)


SORT_OPTIONS = (("newest", "Newest first"), ("oldest", "Oldest first"),
                ("attention", "Needs attention first"))


def _assignment_times() -> dict[int, dict]:
    """Latest/active activation assignment per linked dashboard job."""
    try:
        rows = assignments.list_all()
    except Exception:  # noqa: BLE001 - the queue must render even if assignments are locked
        rows = []
    chosen: dict[int, dict] = {}
    for row in rows:
        job_id = row.get("job_id")
        if job_id is None:
            continue
        key = int(job_id)
        existing = chosen.get(key)
        if existing is None:
            chosen[key] = row
            continue
        row_active = row.get("status") in (assignments.PENDING, assignments.RUNNING)
        existing_active = existing.get("status") in (assignments.PENDING, assignments.RUNNING)
        if (row_active and not existing_active) or (
                row_active == existing_active
                and int(row.get("id") or 0) > int(existing.get("id") or 0)):
            chosen[key] = row
    return chosen


def _context(request: Request) -> dict:
    statuses, trunk_id, q = _filters(request)
    archived = str(request.query_params.get("archived", "")).strip().lower() in (
        "1", "on", "true", "yes")
    page = _parse_page(request)
    sort = _parse_sort(request)
    rows, total = jobs.queue_jobs(statuses=statuses, trunk_id=trunk_id, q=q,
                                  page=page, page_size=PAGE_SIZE, sort=sort,
                                  include_archived=archived)
    pages = max(1, math.ceil(total / PAGE_SIZE)) if total else 1
    base = _base_query(statuses, trunk_id, q, sort, archived)
    notice = request.query_params.get("notice", "").strip()
    notices = {"draft_discarded": "Task deleted.",
               "task_deleted": "Task deleted.",
               "task_discarded": "Task discarded.",
               "file_removed": "Source file removed."}
    for row in rows:
        row["display_name"] = (
            row.get("requested_deck_name")
            or domain.build_deck_name(row.get("trunk_name") or "",
                                      row.get("effective_date"))
            or f"Task #{row['id']}")
    counts = jobs.status_counts()
    attention = counts.get("needs_input", 0) + counts.get("failed", 0)
    attention_parts = []
    if counts.get("needs_input"):
        attention_parts.append(f"{counts['needs_input']} needs input")
    if counts.get("failed"):
        attention_parts.append(f"{counts['failed']} failed")
    ready = counts.get("ready_for_review", 0)
    scheduled = counts.get("scheduled", 0)
    active = counts.get("active", 0)
    scheduled_parts = []
    if scheduled:
        scheduled_parts.append(f"{scheduled} scheduled")
    if active:
        scheduled_parts.append(f"{active} active")
    summary = {
        "needs_attention": attention,
        "needs_detail": " · ".join(attention_parts) or "Nothing needs attention",
        "ready_for_review": ready,
        "ready_detail": "Awaiting your approval" if ready else "Nothing to review",
        "scheduled_active": scheduled + active,
        "scheduled_detail": " · ".join(scheduled_parts) or "No upcoming activations",
    }
    assignment_map = _assignment_times()
    for row in rows:
        assignment = assignment_map.get(int(row["id"]))
        scheduled_at = None
        if (assignment
                and assignment.get("status") in (assignments.PENDING, assignments.RUNNING)):
            scheduled_at = assignment.get("run_at")
        row["scheduled_at"] = scheduled_at
        row["failure_stage"] = row.get("failure_stage")
    start_index = (page - 1) * PAGE_SIZE + 1 if total else 0
    end_index = min(page * PAGE_SIZE, total) if total else 0
    return {
        "notice": notices.get(notice),
        "rows": rows,
        "total": total,
        "page": page,
        "pages": pages,
        "has_filters": bool(statuses or trunk_id is not None or q or archived),
        "include_archived": archived,
        "start_index": start_index,
        "end_index": end_index,
        "summary": summary,
        "base_query": base,
        "statuses": statuses,
        "trunk_id": trunk_id,
        "q": q,
        "sort": sort,
        "sort_options": SORT_OPTIONS,
        "trunks": directory.list_trunks(),
        "status_options": jobs.STATUSES,
        "deletable_statuses": jobs.DELETABLE_STATUSES,
        "rows_url": "/dashboard/partial/rows" + (f"?{base}" if base else ""),
    }


@router.get("/dashboard", response_class=HTMLResponse)
@router.get("/queue", response_class=HTMLResponse)
def queue_page(request: Request) -> HTMLResponse:
    return render(request, "queue/list.html", _context(request))


@router.get("/dashboard/partial/rows", response_class=HTMLResponse)
@router.get("/queue/partial/rows", response_class=HTMLResponse)
def queue_rows(request: Request) -> HTMLResponse:
    return render(request, "queue/_rows.html", _context(request))
