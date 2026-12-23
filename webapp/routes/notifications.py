"""Dedicated Settings → Notifications page and email-recipient/outbox mutations."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

import admin_audit
import notify
import web_log
from webapp.deps import csrf_protect, render

router = APIRouter()

_BASE = "/settings/notifications"
_NOTICES = {
    "email_imported": "Recipients imported from .env and are now managed here.",
    "email_recipient_added": "Email recipient added.",
    "email_recipient_updated": "Email recipient updated.",
    "email_recipient_enabled": "Email recipient enabled.",
    "email_recipient_disabled": "Email recipient disabled.",
    "email_recipient_deleted": "Email recipient removed.",
    "email_options_saved": "Sender and subject options saved.",
    "email_events_saved": "Email event preferences saved.",
    "email_test_sent": "Test email queued for the worker to deliver to the active recipients.",
    "email_failed_retried": "Failed notifications requeued for delivery.",
    "email_no_failed": "There are no failed notifications to retry.",
}
_EMAIL_TEST_COOLDOWN_SECONDS = 2


def _require_admin(request: Request) -> None:
    if request.session.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin role required")


def _actor(request: Request) -> str:
    return request.session.get("user") or "operator"


def _notice(request: Request) -> str | None:
    return _NOTICES.get(str(request.query_params.get("notice") or ""))


def _notifications_context() -> dict:
    return {
        "notifications": notify.queue_summary(),
        "email_settings": notify.email_settings_summary(),
        "email_errors": [],
        "email_values": {"email": "", "name": ""},
        "email_edit_id": None,
        "email_edit_values": {"email": "", "name": ""},
        "recent_notifications": notify.recent_notifications(limit=15),
    }


def _render_notifications(request: Request, *, status_code: int = 200,
                          email_errors: list[str] | None = None,
                          email_values: dict | None = None,
                          email_edit_id: int | None = None,
                          email_edit_values: dict | None = None) -> HTMLResponse:
    context = _notifications_context()
    notice = _notice(request)
    if notice:
        context["notice"] = notice
    if email_errors:
        context["email_errors"] = list(email_errors)
    if email_values is not None:
        context["email_values"] = email_values
    if email_edit_id is not None:
        context["email_edit_id"] = int(email_edit_id)
        context["email_edit_values"] = email_edit_values or {"email": "", "name": ""}
    return render(request, "settings/notifications.html", context, status_code=status_code)


@router.get(_BASE, response_class=HTMLResponse,
            dependencies=[Depends(_require_admin)])
def notifications_page(request: Request) -> HTMLResponse:
    return _render_notifications(request)


@router.post(f"{_BASE}/manage", response_class=HTMLResponse,
             dependencies=[Depends(csrf_protect), Depends(_require_admin)])
def email_manage(request: Request) -> HTMLResponse:
    actor = _actor(request)
    try:
        imported = notify.start_managing_email_recipients()
    except Exception as exc:  # noqa: BLE001 - show the validation/config error in the card
        return _render_notifications(request, status_code=400, email_errors=[str(exc)])
    admin_audit.emit("email_recipients_imported", actor=actor, target_type="settings",
                     target_id="email_recipients", imported=imported)
    web_log.emit_request("email_recipients_imported", request, status=303, actor=actor,
                         imported=imported)
    return RedirectResponse(f"{_BASE}?notice=email_imported", status_code=303)


@router.post(f"{_BASE}/recipients", response_class=HTMLResponse,
             dependencies=[Depends(csrf_protect), Depends(_require_admin)])
def email_recipient_add(request: Request, email: str = Form(""),
                        name: str = Form("")) -> HTMLResponse:
    actor = _actor(request)
    values = {"email": str(email or "").strip(), "name": str(name or "").strip()}
    try:
        created = notify.add_email_recipient(values["email"], values["name"])
    except Exception as exc:  # noqa: BLE001
        return _render_notifications(request, status_code=400, email_errors=[str(exc)],
                                     email_values=values)
    admin_audit.emit("email_recipient_added", actor=actor, target_type="email_recipient",
                     target_id=created["id"], details={"email": created["email"],
                                                       "name": created["name"]})
    web_log.emit_request("email_recipient_added", request, status=303, actor=actor,
                         recipient_id=created["id"])
    return RedirectResponse(f"{_BASE}?notice=email_recipient_added", status_code=303)


@router.post(f"{_BASE}/recipients/{{recipient_id}}", response_class=HTMLResponse,
             dependencies=[Depends(csrf_protect), Depends(_require_admin)])
def email_recipient_update(request: Request, recipient_id: int,
                           email: str = Form(""), name: str = Form("")) -> HTMLResponse:
    actor = _actor(request)
    values = {"email": str(email or "").strip(), "name": str(name or "").strip()}
    try:
        updated = notify.update_email_recipient(recipient_id, values["email"], values["name"])
    except LookupError as exc:
        return _render_notifications(request, status_code=404, email_errors=[str(exc)])
    except Exception as exc:  # noqa: BLE001
        return _render_notifications(request, status_code=400, email_errors=[str(exc)],
                                     email_edit_id=recipient_id, email_edit_values=values)
    admin_audit.emit("email_recipient_updated", actor=actor, target_type="email_recipient",
                     target_id=updated["id"], details={"email": updated["email"],
                                                       "name": updated["name"]})
    web_log.emit_request("email_recipient_updated", request, status=303, actor=actor,
                         recipient_id=updated["id"])
    return RedirectResponse(f"{_BASE}?notice=email_recipient_updated", status_code=303)


@router.post(f"{_BASE}/recipients/{{recipient_id}}/toggle",
             dependencies=[Depends(csrf_protect), Depends(_require_admin)])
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
    return RedirectResponse(f"{_BASE}?notice={notice}", status_code=303)


@router.post(f"{_BASE}/recipients/{{recipient_id}}/delete",
             response_class=HTMLResponse,
             dependencies=[Depends(csrf_protect), Depends(_require_admin)])
def email_recipient_delete(request: Request, recipient_id: int,
                           confirm: str = Form("")) -> HTMLResponse:
    actor = _actor(request)
    if str(confirm or "").strip().lower() not in ("1", "on", "true", "yes"):
        return _render_notifications(
            request, status_code=400,
            email_errors=["Confirm recipient deletion before removing it."])
    try:
        removed = notify.delete_email_recipient(recipient_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    admin_audit.emit("email_recipient_deleted", actor=actor, target_type="email_recipient",
                     target_id=removed["id"], details={"email": removed["email"],
                                                       "name": removed["name"]})
    web_log.emit_request("email_recipient_deleted", request, status=303, actor=actor,
                         recipient_id=removed["id"])
    return RedirectResponse(f"{_BASE}?notice=email_recipient_deleted", status_code=303)


@router.post(f"{_BASE}/options", response_class=HTMLResponse,
             dependencies=[Depends(csrf_protect), Depends(_require_admin)])
def email_options_save(request: Request, email_from: str = Form(""),
                       email_subject_prefix: str = Form("")) -> HTMLResponse:
    actor = _actor(request)
    try:
        saved = notify.save_email_options(email_from=email_from,
                                          subject_prefix=email_subject_prefix)
    except Exception as exc:  # noqa: BLE001
        return _render_notifications(request, status_code=400, email_errors=[str(exc)])
    admin_audit.emit("email_options_changed", actor=actor, target_type="settings",
                     target_id="email_options",
                     details={"email_from": saved["email_from"] or None,
                              "subject_prefix": saved["subject_prefix"] or None})
    web_log.emit_request("email_options_changed", request, status=303, actor=actor)
    return RedirectResponse(f"{_BASE}?notice=email_options_saved", status_code=303)


@router.post(f"{_BASE}/test", response_class=HTMLResponse,
             dependencies=[Depends(csrf_protect), Depends(_require_admin)])
def email_test_send(request: Request) -> HTMLResponse:
    actor = _actor(request)
    settings = notify.email_settings_summary()
    if not settings["email_channel"]:
        return _render_notifications(
            request, status_code=400,
            email_errors=["Email channel is not enabled — set NOTIFY_CHANNEL=email in .env."])
    if not settings["smtp_configured"]:
        return _render_notifications(
            request, status_code=400,
            email_errors=["SMTP is not configured — set NOTIFY_SMTP_HOST in .env."])
    if not settings["active_count"]:
        return _render_notifications(
            request, status_code=400,
            email_errors=["Add or enable at least one email recipient first."])
    if not notify.claim_email_test_slot(_EMAIL_TEST_COOLDOWN_SECONDS):
        return _render_notifications(
            request, status_code=429,
            email_errors=["Wait a moment before sending another test email."])
    result = notify.send(
        "test_email",
        "This is a test notification from Dumm-E. Email delivery is working.",
        level="info",
        details={"requested_by": actor, "active_recipients": settings["active_count"]},
        deliver_now=False)
    if not result.get("queued"):
        return _render_notifications(
            request, status_code=502,
            email_errors=[f"Test email failed: {result.get('error') or 'unknown error'}"])
    web_log.emit_request("email_test_sent", request, status=303, actor=actor,
                         recipients=settings["active_count"])
    return RedirectResponse(f"{_BASE}?notice=email_test_sent", status_code=303)


@router.post(f"{_BASE}/events", response_class=HTMLResponse,
             dependencies=[Depends(csrf_protect), Depends(_require_admin)])
async def email_events_save(request: Request) -> HTMLResponse:
    actor = _actor(request)
    form = await request.form()
    enabled = {}
    for key, _label in notify.email_event_groups():
        enabled[key] = str(form.get(key) or "").strip().lower() in (
            "1", "on", "true", "yes")
    try:
        saved = notify.save_email_event_preferences(enabled)
    except Exception as exc:  # noqa: BLE001
        return _render_notifications(request, status_code=400, email_errors=[str(exc)])
    admin_audit.emit("email_events_changed", actor=actor, target_type="settings",
                     target_id="email_events", details={"events": saved})
    web_log.emit_request("email_events_changed", request, status=303, actor=actor)
    return RedirectResponse(f"{_BASE}?notice=email_events_saved", status_code=303)


@router.post(f"{_BASE}/retry-failed", response_class=HTMLResponse,
             dependencies=[Depends(csrf_protect), Depends(_require_admin)])
def email_retry_failed(request: Request, notification_id: str = Form("")) -> HTMLResponse:
    actor = _actor(request)
    ids = [int(notification_id)] if str(notification_id).strip().isdigit() else []
    count = notify.retry_failed_notifications(ids=ids or None)
    admin_audit.emit("email_notifications_retried", actor=actor, target_type="settings",
                     target_id="notifications", details={"count": count,
                                                         "ids": ids or None})
    web_log.emit_request("email_notifications_retried", request, status=303,
                         actor=actor, count=count)
    notice = "email_failed_retried" if count else "email_no_failed"
    return RedirectResponse(f"{_BASE}?notice={notice}", status_code=303)
