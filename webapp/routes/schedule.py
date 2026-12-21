"""Schedule screen: upcoming activations and history across all trunks."""
from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

import assignments
import directory
import domain
import jobs
from webapp.deps import render

router = APIRouter()
UPCOMING_STATUSES = ("scheduled",)
AWAITING_STATUSES = ("uploaded",)
HISTORY_STATUSES = ("active", "rolled_back", "failed")
SORT_OPTIONS = (
    ("soonest", "Soonest first"),
    ("newest", "Newest first"),
    ("oldest", "Oldest first"),
)


def _job_assignments() -> dict[int, dict]:
    try:
        rows = assignments.list_all()
    except Exception:  # noqa: BLE001 - the page must render even if the queue is unavailable
        rows = []
    latest: dict[int, dict] = {}
    for row in rows:
        job_id = row.get("job_id")
        if job_id is None:
            continue
        key = int(job_id)
        existing = latest.get(key)
        if existing is None:
            latest[key] = row
            continue
        # Prefer an active schedule, otherwise the newest row.
        row_active = row.get("status") in (assignments.PENDING, assignments.RUNNING)
        existing_active = existing.get("status") in (assignments.PENDING, assignments.RUNNING)
        if (row_active and not existing_active) or (
                row_active == existing_active and int(row.get("id") or 0) > int(existing.get("id") or 0)):
            latest[key] = row
    return latest


def _event_time(job_id: int, actions: tuple[str, ...]) -> str | None:
    try:
        events = jobs.events_for(int(job_id))
    except Exception:  # noqa: BLE001 - history must render even if events are locked
        return None
    for event in reversed(events):
        if event.get("action") in actions:
            return event.get("ts")
    return None


def _context(request: Request) -> dict:
    tab = request.query_params.get("tab", "upcoming").strip().lower()
    if tab == "scheduled":
        tab = "upcoming"
    if tab not in ("upcoming", "awaiting", "history"):
        tab = "upcoming"
    q = request.query_params.get("q", "").strip()
    trunk_raw = request.query_params.get("trunk", "").strip()
    trunk_id = int(trunk_raw) if trunk_raw.isdigit() else None
    sort = request.query_params.get("sort", "soonest").strip().lower()
    if sort not in {key for key, _ in SORT_OPTIONS}:
        sort = "soonest"
    if tab == "upcoming":
        allowed = UPCOMING_STATUSES
    elif tab == "awaiting":
        allowed = AWAITING_STATUSES
    else:
        allowed = HISTORY_STATUSES
    all_jobs = jobs.list_jobs()
    assignment_map = _job_assignments()
    trunks = directory.list_trunks()
    trunk_names = {int(t["id"]): t["name"] for t in trunks}
    rows: list[dict] = []
    needle = q.lower()
    for job in all_jobs:
        if job.get("status") not in allowed:
            continue
        if (tab == "history" and job.get("status") == "failed"
                and job.get("failure_stage") != "activation"):
            continue
        if trunk_id is not None and job.get("trunk_id") != trunk_id:
            continue
        trunk_name = trunk_names.get(int(job["trunk_id"])) if job.get("trunk_id") is not None else None
        if not trunk_name:
            trunk_name = f"Trunk #{job['trunk_id']}" if job.get("trunk_id") is not None else "No trunk"
        display_name = (
            job.get("requested_deck_name")
            or domain.build_deck_name(trunk_name, job.get("effective_date"))
            or f"Task #{job['id']}")
        if needle and needle not in display_name.lower() and needle not in trunk_name.lower():
            continue
        assignment = assignment_map.get(int(job["id"]))
        scheduled_at = None
        if assignment and assignment.get("status") in (assignments.PENDING, assignments.RUNNING):
            scheduled_at = assignment.get("run_at")
        row = dict(job)
        row.update({
            "display_name": display_name,
            "trunk_name": trunk_name,
            "scheduled_at": scheduled_at,
            "event_at": (_event_time(int(job["id"]),
                                     ("activated", "rolled_back", "activation_failed",
                                      "missed_schedule", "activation_rescheduled"))
                         if tab == "history" else None),
        })
        rows.append(row)

    if tab == "upcoming":
        if sort == "newest":
            rows.sort(key=lambda r: r.get("updated_at") or "", reverse=True)
        elif sort == "oldest":
            rows.sort(key=lambda r: r.get("updated_at") or "")
        else:
            rows.sort(key=lambda r: (r.get("scheduled_at") is None,
                                     r.get("scheduled_at") or "",
                                     int(r["id"])))
    else:
        if sort == "oldest":
            rows.sort(key=lambda r: r.get("updated_at") or "")
        else:
            rows.sort(key=lambda r: (r.get("updated_at") or "", int(r["id"])), reverse=True)
    change_job = None
    change_raw = request.query_params.get("change_job", "").strip()
    if change_raw.isdigit():
        chosen = next((item for item in all_jobs if int(item["id"]) == int(change_raw)), None)
        if chosen is not None and chosen.get("status") in ("uploaded", "scheduled"):
            chosen_trunk_id = chosen.get("trunk_id")
            chosen_trunk = trunk_names.get(int(chosen_trunk_id)) if chosen_trunk_id is not None else None
            chosen_trunk = chosen_trunk or (f"Trunk #{chosen_trunk_id}" if chosen_trunk_id is not None else "No trunk")
            assignment = assignment_map.get(int(chosen["id"]))
            run_at = assignment.get("run_at") if assignment else None
            date_part = chosen.get("effective_date") or ""
            time_part = "00:00"
            if run_at and "T" in str(run_at):
                date_part, raw_time = str(run_at).split("T", 1)
                time_part = raw_time[:5]
            pending_rows: list[dict] = []
            if chosen_trunk_id is not None:
                try:
                    pending_rows = assignments.pending_for_trunk(int(chosen_trunk_id))
                except Exception:  # noqa: BLE001
                    pending_rows = []
            own_pending = bool(pending_rows) and all(
                int(row.get("job_id") or 0) == int(chosen["id"]) for row in pending_rows)
            change_job = {
                "job": chosen,
                "display_name": (
                    chosen.get("requested_deck_name")
                    or domain.build_deck_name(chosen_trunk, chosen.get("effective_date"))
                    or f"Task #{chosen['id']}"),
                "trunk_name": chosen_trunk,
                "date": date_part,
                "time": time_part,
                "pending": pending_rows,
                "own_pending": own_pending,
                "existing_run_at": run_at,
                "assignment": assignment,
            }
    return {
        "tab": tab,
        "rows": rows,
        "total": len(rows),
        "q": q,
        "trunk_id": trunk_id,
        "sort": sort,
        "sort_options": SORT_OPTIONS,
        "trunks": trunks,
        "change_job": change_job,
    }


@router.get("/schedule", response_class=HTMLResponse)
def schedule_page(request: Request) -> HTMLResponse:
    return render(request, "schedule/list.html", _context(request))
