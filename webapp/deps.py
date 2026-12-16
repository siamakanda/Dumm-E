"""Request helpers/dependencies shared by the dashboard routes."""
from __future__ import annotations

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse

import health
from webapp import security

UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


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
            provided = form.get("csrf_token")
    if not security.valid_csrf(expected, provided):
        raise HTTPException(status_code=403, detail="CSRF validation failed")


def worker_badge(level: str) -> str:
    return {"ok": "Worker OK", "warn": "Worker stale", "fail": "Worker down"}.get(
        level, "Worker unknown")


def render(request: Request, name: str, context: dict | None = None,
           status_code: int = 200) -> HTMLResponse:
    """Render a template with the shared shell context (csrf, user, worker pill)."""
    templates = request.app.state.templates
    session = request.session
    ctx = {
        "request": request,
        "user": session.get("user"),
        "csrf_token": session.get("csrf_token", ""),
    }
    if ctx["user"]:
        try:
            level, message, age = health.worker_state()
            ctx["worker"] = {"level": level, "message": message, "age": age,
                             "label": worker_badge(level)}
        except Exception:  # noqa: BLE001 - the shell must render even if the DB is broken
            ctx["worker"] = {"level": "fail", "message": "Cannot read worker heartbeat",
                             "age": None, "label": worker_badge("fail")}
        try:
            ctx["activity"] = health.background_activity()
        except Exception:  # noqa: BLE001
            ctx["activity"] = {"busy": False, "level": "fail", "label": "Worker unknown",
                               "items": [], "worker_level": "fail", "message": ""}
    ctx.update(context or {})
    return templates.TemplateResponse(
        request=request, name=name, context=ctx, status_code=status_code)
