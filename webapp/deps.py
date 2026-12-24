"""Request helpers/dependencies shared by the dashboard routes."""
from __future__ import annotations

import datetime as dt
import json

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse

import commands
import health
import web_log
from webapp import security

UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}



def actor(request: Request) -> str:
    """The signed-in username recorded on audit/log entries (fallback for background calls)."""
    return request.session.get("user") or "operator"



def require_admin(request: Request) -> None:
    """Raise 403 unless the signed-in session has the admin role."""
    if request.session.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin role required")



def notice_for(request: Request, notices: dict[str, str]) -> str | None:
    """Resolve a ``?notice=<code>`` flash code against a route's notice table."""
    return notices.get(str(request.query_params.get("notice") or ""))



def parse_page(params) -> int:
    """1-based page number from a query-params mapping; malformed values fall back to 1."""
    raw = params.get("page", "1")
    return int(raw) if raw.isdigit() and int(raw) > 0 else 1



def latest_sync() -> dict | None:
    """The newest queued/completed trunk-sync command, with its JSON result decoded."""
    try:
        rows = [row for row in commands.list_all() if row["kind"] == "sync_trunks"]
    except Exception:  # noqa: BLE001 - the dashboard must still render if the queue is locked
        return None
    if not rows:
        return None
    row = dict(rows[-1])
    raw_result = row.get("result_json")
    try:
        row["result"] = json.loads(raw_result) if isinstance(raw_result, str) and raw_result else None
    except ValueError:
        row["result"] = None
    return row


async def csrf_protect(request: Request) -> None:
    """Reject unsafe methods without a valid CSRF token (header or form field)."""
    if request.method.upper() not in UNSAFE_METHODS:
        return
    expected = request.session.get("csrf_token")
    provided = request.headers.get("X-CSRF-Token")
    if not provided:
        content_type = request.headers.get("content-type", "")
        if "form" in content_type:
            form = await request.form()
            token = form.get("csrf_token")
            provided = token if isinstance(token, str) else None
    if not security.valid_csrf(expected, provided):
        web_log.emit_request("csrf_rejected", request, level="warn", status=403,
                             reason="CSRF validation failed")
        raise HTTPException(status_code=403, detail="CSRF validation failed")



def worker_badge(level: str) -> str:
    return {"ok": "Worker OK", "warn": "Worker stale", "fail": "Worker down"}.get(
        level, "Worker unknown")



def _short_utc_time(stamp) -> str | None:
    if not stamp:
        return None
    try:
        moment = dt.datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return str(stamp)
    if moment.tzinfo is not None:
        moment = moment.astimezone(dt.timezone.utc)
    return moment.strftime("%H:%M UTC")


_UTC_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
               "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")



def _utc_now_context() -> dict:
    """Server-rendered initial UTC clock values; app.js keeps the clock ticking."""
    moment = dt.datetime.now(dt.timezone.utc)
    label = (f"{moment.day:02d} {_UTC_MONTHS[moment.month - 1]} {moment.year} · "
             f"{moment:%H:%M:%S} UTC")
    return {
        "utc_now_iso": moment.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "utc_now_label": label,
        "utc_now_epoch_ms": int(moment.timestamp() * 1000),
    }



def render(request: Request, name: str, context: dict | None = None,
           status_code: int = 200) -> HTMLResponse:
    """Render a template with the shared shell context (csrf, user, worker pill)."""
    templates = request.app.state.templates
    session = request.session
    ctx = {
        "request": request,
        "user": session.get("user"),
        "csrf_token": session.get("csrf_token", ""),
        "current_user": {
            "id": session.get("user_id"),
            "username": session.get("user"),
            "display_name": session.get("display_name") or session.get("user"),
            "role": session.get("role") or "operator",
        },
        "is_admin": session.get("role") == "admin",
        **_utc_now_context(),
    }
    if ctx["user"]:
        try:
            activity = health.background_activity()
            level = activity.get("worker_level", "fail")
            ctx["activity"] = activity
            try:
                last_seen = _short_utc_time(health.heartbeat())
            except Exception:  # noqa: BLE001
                last_seen = None
            ctx["worker"] = {"level": level, "message": activity.get("message", ""),
                             "age": None, "label": worker_badge(level),
                             "last_seen": last_seen}
        except Exception:  # noqa: BLE001 - the shell must render even if the DB is broken
            ctx["worker"] = {"level": "fail", "message": "Cannot read worker heartbeat",
                             "age": None, "label": worker_badge("fail"),
                             "last_seen": None}
            ctx["activity"] = {"busy": False, "level": "fail", "label": "Worker unknown",
                               "items": [], "worker_level": "fail", "message": ""}
        try:
            import portal_health
            ctx["portal_health"] = portal_health.summary()
        except Exception:  # noqa: BLE001 - portal health is informational, never fatal
            ctx["portal_health"] = {
                "status": "unknown", "level": "info",
                "label": "Portal API health unavailable", "checks": [], "failing": [],
                "last_checked_at": None, "last_success_at": None,
                "first_failure_at": None, "blocked": False, "enabled": False,
            }
    ctx.update(context or {})
    return templates.TemplateResponse(
        request=request, name=name, context=ctx, status_code=status_code)
