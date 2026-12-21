"""Health probe, root redirect and the /system page (DASHBOARD_PLAN D0)."""
from __future__ import annotations

import datetime as dt
import json

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

import admin_audit
import backup
import commands as commands_queue
import directory
import health
import learning
import notify
import timing
import web_log
import worker_log
from webapp import security
from webapp.deps import csrf_protect, render

router = APIRouter()

_PASSWORD_NOTICES = {
    "password_changed": "Dashboard password updated. Use the new password the next time you sign in.",
}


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
    context = _system_context()
    notice = _PASSWORD_NOTICES.get(str(request.query_params.get("notice") or ""))
    if notice:
        context["notice"] = notice
    return render(request, "system.html", context)


def _system_context() -> dict:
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
    return {
        "info": health.system_info(),
        "recent_commands": recent_commands,
        "recent_events": recent_events,
        "recent_security": recent_security,
        "timing_summary": timing_summary,
        "trunks": trunks,
        "latest_sync": _latest_sync(),
        "profiles": profiles,
        "backup_summary": _backup_summary(),
        "notifications": notify.queue_summary(),
        "password_errors": [],
    }


@router.post("/system/password", response_class=HTMLResponse,
             dependencies=[Depends(csrf_protect)])
async def change_password(request: Request, current_password: str = Form(""),
                           new_password: str = Form(""),
                           confirm_password: str = Form("")):
    """Change the dashboard password after verifying the current one.

    Persists the new scrypt hash in SQLite; ``.env`` is never rewritten and stays the fallback.
    """
    from webapp.routes.auth import _client_ip

    actor = request.session.get("user") or "operator"
    ip = _client_ip(request)
    if security.password_throttle.is_blocked(ip):
        web_log.emit_request("password_change_throttled", request, level="warn",
                             status=429, reason="too many failed attempts")
        context = _system_context()
        context["password_errors"] = ["Too many failed attempts. Try again later."]
        return render(request, "system.html", context, status_code=429)
    current_hash = security.active_password_hash()
    errors: list[str] = []
    if not current_password or not security.verify_password(current_password, current_hash):
        security.password_throttle.record_failure(ip)
        web_log.emit_request("password_change_failed", request, level="warn", status=400,
                             reason="current password incorrect")
        errors.append("Current password is incorrect.")
    else:
        problem = security.validate_new_password(
            new_password, confirm_password, current_hash=current_hash)
        if problem:
            errors.append(problem)
    if errors:
        context = _system_context()
        context["password_errors"] = errors
        return render(request, "system.html", context, status_code=400)
    try:
        new_epoch = security.save_password_hash(security.hash_password(new_password))
    except Exception:  # noqa: BLE001 - report without leaking the password or hash
        web_log.emit_request("password_change_failed", request, level="error", status=500,
                             reason="could not persist new password")
        context = _system_context()
        context["password_errors"] = ["Could not save the new password. Try again."]
        return render(request, "system.html", context, status_code=500)
    security.password_throttle.reset(ip)
    request.session["pw_epoch"] = new_epoch
    request.session["csrf_token"] = security.new_csrf_token()
    web_log.emit_request("password_changed", request, status=303)
    admin_audit.emit("dashboard_password_changed", actor=actor,
                     target_type="settings", target_id="dashboard_password")
    return RedirectResponse("/system?notice=password_changed", status_code=303)
