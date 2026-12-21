"""Health probe, root redirect and the /system page (DASHBOARD_PLAN D0)."""
from __future__ import annotations

import datetime as dt
import json

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

import backup
import commands as commands_queue
import directory
import health
import learning
import timing
import web_log
import worker_log
from webapp.deps import render

router = APIRouter()


@router.get("/healthz")
def healthz() -> JSONResponse:
    return JSONResponse({"status": "ok"})


@router.get("/")
def root() -> RedirectResponse:
    return RedirectResponse("/system", status_code=303)


@router.get("/partial/activity", response_class=HTMLResponse)
def activity_partial(request: Request) -> HTMLResponse:
    return render(request, "_activity.html")


def _latest_sync() -> dict | None:
    try:
        rows = [row for row in commands_queue.list_all() if row["kind"] == "sync_trunks"]
    except Exception:  # noqa: BLE001
        return None
    if not rows:
        return None
    row = dict(rows[-1])
    try:
        row["result"] = json.loads(row.get("result_json")) if row.get("result_json") else None
    except ValueError:
        row["result"] = None
    return row


def _backup_summary() -> dict:
    try:
        latest = backup.latest_backup()
        moment = dt.datetime.fromtimestamp(latest.stat().st_mtime, tz=dt.timezone.utc)
        return {"ok": True, "label": "Latest snapshot available",
                "when": moment.strftime("%d %b · %H:%M UTC"), "name": latest.name}
    except Exception:  # noqa: BLE001
        return {"ok": False, "label": "No backup found", "when": None, "name": None}


@router.get("/system", response_class=HTMLResponse)
def system_page(request: Request) -> HTMLResponse:
    try:
        recent_commands = list(reversed(commands_queue.list_all()[-20:]))
    except Exception:  # noqa: BLE001 - the System page must still render
        recent_commands = []
    try:
        recent_events = worker_log.tail(20)
    except Exception:  # noqa: BLE001
        recent_events = []
    try:
        recent_security = web_log.tail(20)
    except Exception:  # noqa: BLE001
        recent_security = []
    try:
        timing_summary = timing.summarize(limit=2000)[:10]
    except Exception:  # noqa: BLE001
        timing_summary = []
    try:
        trunks = directory.list_trunks()
    except Exception:  # noqa: BLE001
        trunks = []
    try:
        profiles = learning.list_profiles()
        for profile in profiles:
            mapped = {key: value for key, value in (profile.get("column_map") or {}).items()
                      if value}
            profile["map_summary"] = ", ".join(f"{key}<-{value}" for key, value in mapped.items())
    except Exception:  # noqa: BLE001
        profiles = []
    return render(request, "system.html", {
        "info": health.system_info(),
        "recent_commands": recent_commands,
        "recent_events": recent_events,
        "recent_security": recent_security,
        "timing_summary": timing_summary,
        "trunks": trunks,
        "latest_sync": _latest_sync(),
        "profiles": profiles,
        "backup_summary": _backup_summary(),
    })
