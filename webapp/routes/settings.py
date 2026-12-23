"""Health probe, root redirect, Settings overview/diagnostics and own-account password."""
from __future__ import annotations

import datetime as dt
import json

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

import admin_audit
import backup
import commands as commands_queue
import config
import directory
import health
import notify
import timing
import web_log
import worker_log
from webapp import security
from webapp.deps import csrf_protect, render

router = APIRouter()

_NOTICES = {
    "password_changed": "Dashboard password updated. Use the new password the next time you sign in.",
}


@router.get("/healthz")
@router.get("/health")
def healthz() -> JSONResponse:
    return JSONResponse({"status": "ok"})


@router.get("/")
def root() -> RedirectResponse:
    return RedirectResponse("/settings", status_code=303)


@router.get("/system")
def legacy_system() -> RedirectResponse:
    """Old Settings URL kept as a redirect for bookmarks and links in earlier emails/logs."""
    return RedirectResponse("/settings", status_code=303)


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


def _require_admin(request: Request) -> None:
    if request.session.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin role required")


def _notice(request: Request) -> str | None:
    return _NOTICES.get(str(request.query_params.get("notice") or ""))


def _overview_context() -> dict:
    try:
        info = health.system_info()
    except Exception:  # noqa: BLE001 - the Settings page must still render
        info = {}
    try:
        trunks = directory.list_trunks()
    except Exception:  # noqa: BLE001
        trunks = []
    try:
        notifications = notify.queue_summary()
    except Exception:  # noqa: BLE001
        notifications = {"channel": "none", "enabled": False, "pending": 0,
                         "sent": 0, "failed": 0, "last_error": None,
                         "last_sent_at": None, "last_failed_at": None}
    return {"info": info, "trunks": trunks, "latest_sync": _latest_sync(),
            "backup_summary": _backup_summary(), "notifications": notifications}


@router.get("/settings", response_class=HTMLResponse)
def settings_overview(request: Request) -> HTMLResponse:
    context = _overview_context()
    notice = _notice(request)
    if notice:
        context["notice"] = notice
    return render(request, "settings/overview.html", context)


def _diagnostics_context() -> dict:
    try:
        recent_commands = list(reversed(commands_queue.list_all()[-20:]))
    except Exception:  # noqa: BLE001 - Diagnostics must still render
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
        info = health.system_info()
    except Exception:  # noqa: BLE001
        info = {}
    return {
        "info": info,
        "recent_commands": recent_commands,
        "recent_events": recent_events,
        "recent_security": recent_security,
        "timing_summary": timing_summary,
        "backup_summary": _backup_summary(),
        "notifications": notify.queue_summary(),
    }


@router.get("/settings/diagnostics", response_class=HTMLResponse,
            dependencies=[Depends(_require_admin)])
def settings_diagnostics(request: Request) -> HTMLResponse:
    return render(request, "settings/diagnostics.html", _diagnostics_context())


def _render_account(request: Request, *, errors: list[str] | None = None,
                    status_code: int = 200) -> HTMLResponse:
    context: dict = {"password_errors": list(errors or [])}
    notice = _notice(request)
    if notice:
        context["notice"] = notice
    return render(request, "settings/account.html", context, status_code=status_code)


@router.get("/settings/account", response_class=HTMLResponse)
def account_page(request: Request) -> HTMLResponse:
    return _render_account(request)


@router.post("/settings/account", response_class=HTMLResponse,
             dependencies=[Depends(csrf_protect)])
@router.post("/system/password", response_class=HTMLResponse,
             dependencies=[Depends(csrf_protect)])
async def change_password(request: Request, current_password: str = Form(""),
                           new_password: str = Form(""),
                           confirm_password: str = Form("")):
    """Change the signed-in user's password after verifying the current one.

    Persists the new scrypt hash in SQLite; ``.env`` is never rewritten and stays the fallback.
    """
    from webapp.routes.auth import _client_ip

    actor = request.session.get("user") or "operator"
    ip = _client_ip(request)
    if security.password_throttle.is_blocked(ip):
        web_log.emit_request("password_change_throttled", request, level="warn",
                             status=429, reason="too many failed attempts")
        return _render_account(request, errors=["Too many failed attempts. Try again later."],
                               status_code=429)
    user_id = request.session.get("user_id")
    current_hash = security.user_password_hash(user_id) if user_id is not None else ""
    errors: list[str] = []
    if (not current_password or not current_hash
            or not security.verify_password(current_password, current_hash)):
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
        return _render_account(request, errors=errors, status_code=400)
    try:
        new_hash = security.hash_password(new_password)
        updated = security.update_user_password(user_id, new_hash)
        username = str(request.session.get("user") or "")
        if username and username.lower() == str(config.WEB_USERNAME or "").lower():
            # Keep the legacy .env/fallback path and its tests in sync for the built-in admin.
            new_epoch = security.save_password_hash(new_hash)
            request.session["pw_epoch"] = new_epoch
        request.session["user_epoch"] = str(updated["session_epoch"])
    except Exception:  # noqa: BLE001 - report without leaking the password or hash
        web_log.emit_request("password_change_failed", request, level="error", status=500,
                             reason="could not persist new password")
        return _render_account(request, errors=["Could not save the new password. Try again."],
                               status_code=500)
    security.password_throttle.reset(ip)
    request.session["csrf_token"] = security.new_csrf_token()
    web_log.emit_request("password_changed", request, status=303)
    admin_audit.emit("dashboard_password_changed", actor=actor,
                     target_type="settings", target_id="dashboard_password")
    return RedirectResponse("/settings/account?notice=password_changed", status_code=303)
