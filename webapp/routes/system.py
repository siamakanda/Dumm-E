"""Health probe, root redirect and the /system page (DASHBOARD_PLAN D0)."""
from __future__ import annotations

import datetime as dt
import json
import threading
import time

from fastapi import APIRouter, Depends, Form, HTTPException, Request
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

_SYSTEM_NOTICES = {
    "password_changed": "Dashboard password updated. Use the new password the next time you sign in.",
    "email_imported": "Recipients imported from .env and are now managed here.",
    "email_recipient_added": "Email recipient added.",
    "email_recipient_updated": "Email recipient updated.",
    "email_recipient_enabled": "Email recipient enabled.",
    "email_recipient_disabled": "Email recipient disabled.",
    "email_recipient_deleted": "Email recipient removed.",
    "email_options_saved": "Sender and subject options saved.",
    "email_test_sent": "Test email accepted for delivery to the active recipients.",
}
_EMAIL_TEST_COOLDOWN_SECONDS = 2.0
_EMAIL_TEST_LOCK = threading.Lock()
_EMAIL_TEST_LAST: dict[str, float] = {}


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
    notice = _SYSTEM_NOTICES.get(str(request.query_params.get("notice") or ""))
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
        "email_settings": notify.email_settings_summary(),
        "email_errors": [],
        "email_values": {"email": "", "name": ""},
        "email_edit_id": None,
        "email_edit_values": {"email": "", "name": ""},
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


def _render_system_page(request: Request, *, status_code: int = 200,
                        email_errors: list[str] | None = None,
                        email_values: dict | None = None,
                        email_edit_id: int | None = None,
                        email_edit_values: dict | None = None) -> HTMLResponse:
    context = _system_context()
    if email_errors:
        context["email_errors"] = list(email_errors)
    if email_values is not None:
        context["email_values"] = email_values
    if email_edit_id is not None:
        context["email_edit_id"] = int(email_edit_id)
        context["email_edit_values"] = email_edit_values or {"email": "", "name": ""}
    return render(request, "system.html", context, status_code=status_code)


def _actor(request: Request) -> str:
    return request.session.get("user") or "operator"


@router.post("/system/email/manage", response_class=HTMLResponse,
             dependencies=[Depends(csrf_protect)])
def email_manage(request: Request) -> HTMLResponse:
    actor = _actor(request)
    try:
        imported = notify.start_managing_email_recipients()
    except Exception as exc:  # noqa: BLE001 - show the validation/config error in the card
        return _render_system_page(request, status_code=400, email_errors=[str(exc)])
    admin_audit.emit("email_recipients_imported", actor=actor, target_type="settings",
                     target_id="email_recipients", imported=imported)
    web_log.emit_request("email_recipients_imported", request, status=303, actor=actor,
                         imported=imported)
    return RedirectResponse("/system?notice=email_imported", status_code=303)


@router.post("/system/email/recipients", response_class=HTMLResponse,
             dependencies=[Depends(csrf_protect)])
def email_recipient_add(request: Request, email: str = Form(""),
                        name: str = Form("")) -> HTMLResponse:
    actor = _actor(request)
    values = {"email": str(email or "").strip(), "name": str(name or "").strip()}
    try:
        created = notify.add_email_recipient(values["email"], values["name"])
    except Exception as exc:  # noqa: BLE001
        return _render_system_page(request, status_code=400, email_errors=[str(exc)],
                                   email_values=values)
    admin_audit.emit("email_recipient_added", actor=actor, target_type="email_recipient",
                     target_id=created["id"], details={"email": created["email"],
                                                       "name": created["name"]})
    web_log.emit_request("email_recipient_added", request, status=303, actor=actor,
                         recipient_id=created["id"])
    return RedirectResponse("/system?notice=email_recipient_added", status_code=303)


@router.post("/system/email/recipients/{recipient_id}", response_class=HTMLResponse,
             dependencies=[Depends(csrf_protect)])
def email_recipient_update(request: Request, recipient_id: int,
                           email: str = Form(""), name: str = Form("")) -> HTMLResponse:
    actor = _actor(request)
    values = {"email": str(email or "").strip(), "name": str(name or "").strip()}
    try:
        updated = notify.update_email_recipient(recipient_id, values["email"], values["name"])
    except LookupError as exc:
        return _render_system_page(request, status_code=404, email_errors=[str(exc)])
    except Exception as exc:  # noqa: BLE001
        return _render_system_page(request, status_code=400, email_errors=[str(exc)],
                                   email_edit_id=recipient_id, email_edit_values=values)
    admin_audit.emit("email_recipient_updated", actor=actor, target_type="email_recipient",
                     target_id=updated["id"], details={"email": updated["email"],
                                                       "name": updated["name"]})
    web_log.emit_request("email_recipient_updated", request, status=303, actor=actor,
                         recipient_id=updated["id"])
    return RedirectResponse("/system?notice=email_recipient_updated", status_code=303)


@router.post("/system/email/recipients/{recipient_id}/toggle",
             dependencies=[Depends(csrf_protect)])
def email_recipient_toggle(request: Request, recipient_id: int) -> RedirectResponse:
    actor = _actor(request)
    try:
        updated = notify.toggle_email_recipient(recipient_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    notice = "email_recipient_enabled" if updated["active"] else "email_recipient_disabled"
    admin_audit.emit("email_recipient_toggled", actor=actor, target_type="email_recipient",
                     target_id=updated["id"], details={"email": updated["email"],
                                                       "active": updated["active"]})
    web_log.emit_request("email_recipient_toggled", request, status=303, actor=actor,
                         recipient_id=updated["id"], active=updated["active"])
    return RedirectResponse(f"/system?notice={notice}", status_code=303)


@router.post("/system/email/recipients/{recipient_id}/delete",
             dependencies=[Depends(csrf_protect)])
def email_recipient_delete(request: Request, recipient_id: int) -> RedirectResponse:
    actor = _actor(request)
    try:
        removed = notify.delete_email_recipient(recipient_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    admin_audit.emit("email_recipient_deleted", actor=actor, target_type="email_recipient",
                     target_id=removed["id"], details={"email": removed["email"],
                                                       "name": removed["name"]})
    web_log.emit_request("email_recipient_deleted", request, status=303, actor=actor,
                         recipient_id=removed["id"])
    return RedirectResponse("/system?notice=email_recipient_deleted", status_code=303)


@router.post("/system/email/options", response_class=HTMLResponse,
             dependencies=[Depends(csrf_protect)])
def email_options_save(request: Request, email_from: str = Form(""),
                       email_subject_prefix: str = Form("")) -> HTMLResponse:
    actor = _actor(request)
    try:
        saved = notify.save_email_options(email_from=email_from,
                                          subject_prefix=email_subject_prefix)
    except Exception as exc:  # noqa: BLE001
        return _render_system_page(request, status_code=400, email_errors=[str(exc)])
    admin_audit.emit("email_options_changed", actor=actor, target_type="settings",
                     target_id="email_options",
                     details={"email_from": saved["email_from"] or None,
                              "subject_prefix": saved["subject_prefix"] or None})
    web_log.emit_request("email_options_changed", request, status=303, actor=actor)
    return RedirectResponse("/system?notice=email_options_saved", status_code=303)


@router.post("/system/email/test", response_class=HTMLResponse,
             dependencies=[Depends(csrf_protect)])
def email_test_send(request: Request) -> HTMLResponse:
    actor = _actor(request)
    settings = notify.email_settings_summary()
    if not settings["email_channel"]:
        return _render_system_page(
            request, status_code=400,
            email_errors=["Email channel is not enabled — set NOTIFY_CHANNEL=email in .env."])
    if not settings["smtp_configured"]:
        return _render_system_page(
            request, status_code=400,
            email_errors=["SMTP is not configured — set NOTIFY_SMTP_HOST in .env."])
    if not settings["active_count"]:
        return _render_system_page(
            request, status_code=400,
            email_errors=["Add or enable at least one email recipient first."])
    now = time.monotonic()
    with _EMAIL_TEST_LOCK:
        last = _EMAIL_TEST_LAST.get(actor)
        if last is not None and now - last < _EMAIL_TEST_COOLDOWN_SECONDS:
            return _render_system_page(
                request, status_code=429,
                email_errors=["Wait a moment before sending another test email."])
        _EMAIL_TEST_LAST[actor] = now
    result = notify.send(
        "test_email",
        "This is a test notification from Dumm-E. Email delivery is working.",
        level="info",
        details={"requested_by": actor, "active_recipients": settings["active_count"]})
    if not (result.get("sent") or result.get("queued")):
        return _render_system_page(
            request, status_code=502,
            email_errors=[f"Test email failed: {result.get('error') or 'unknown error'}"])
    web_log.emit_request("email_test_sent", request, status=303, actor=actor,
                         recipients=settings["active_count"])
    return RedirectResponse("/system?notice=email_test_sent", status_code=303)
