"""Health probe, root redirect and the /system page (DASHBOARD_PLAN D0)."""
from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

import commands as commands_queue
import health
import timing
import worker_log
from webapp.deps import render, worker_badge

router = APIRouter()


@router.get("/healthz")
def healthz() -> JSONResponse:
    return JSONResponse({"status": "ok"})


@router.get("/")
def root() -> RedirectResponse:
    return RedirectResponse("/system", status_code=303)


@router.get("/partial/activity", response_class=HTMLResponse)
def activity_partial(request: Request) -> HTMLResponse:
    return render(request, "_activity.html", {"activity": health.background_activity()})


@router.get("/system", response_class=HTMLResponse)
def system_page(request: Request) -> HTMLResponse:
    level, message, age = health.worker_state()
    worker = {"level": level, "message": message, "age": age,
              "label": worker_badge(level)}
    try:
        recent_commands = list(reversed(commands_queue.list_all()[-20:]))
    except Exception:  # noqa: BLE001 - the System page must still render
        recent_commands = []
    try:
        recent_events = worker_log.tail(20)
    except Exception:  # noqa: BLE001
        recent_events = []
    try:
        timing_summary = timing.summarize(limit=2000)[:10]
    except Exception:  # noqa: BLE001
        timing_summary = []
    return render(request, "system.html", {
        "worker": worker,
        "info": health.system_info(),
        "recent_commands": recent_commands,
        "recent_events": recent_events,
        "timing_summary": timing_summary,
    })
