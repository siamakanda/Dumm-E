"""Login/logout routes (single operator, CSRF-protected, throttled)."""
from __future__ import annotations

import ipaddress

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

import web_log
from webapp import security
from webapp.deps import csrf_protect, render

router = APIRouter()


def _valid_ip(value: str) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return str(ipaddress.ip_address(text))
    except ValueError:
        return None


def _client_ip(request: Request) -> str:
    """The peer address the proxy saw, not an attacker-supplied forwarded entry.

    nginx overwrites ``X-Real-IP`` with ``$remote_addr`` and *appends* the peer to any client
    ``X-Forwarded-For`` header. So the left-most forwarded entry is client-controlled (rotating
    it would reset the login throttle); prefer ``X-Real-IP`` and then the right-most forwarded
    entry, which is the address the closest proxy actually saw.
    """
    real = _valid_ip(request.headers.get("x-real-ip", ""))
    if real:
        return real
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        for entry in reversed(forwarded.split(",")):
            candidate = _valid_ip(entry)
            if candidate:
                return candidate
    return request.client.host if request.client else "unknown"


@router.get("/login", response_class=HTMLResponse)
def login_form(request: Request) -> HTMLResponse:
    token = request.session.get("csrf_token") or security.new_csrf_token()
    request.session["csrf_token"] = token
    return render(request, "login.html", {"error": None})


@router.post("/login", response_class=HTMLResponse,
             dependencies=[Depends(csrf_protect)])
async def login_submit(request: Request, username: str = Form(""),
                       password: str = Form("")) -> HTMLResponse:
    ip = _client_ip(request)
    attempted = str(username or "").strip()[:64] or None
    if security.login_throttle.is_blocked(ip):
        web_log.emit_request("login_throttled", request, level="warn", status=429,
                             attempted_user=attempted, reason="too many failed attempts")
        return render(request, "login.html",
                      {"error": "Too many failed attempts. Try again later."},
                      status_code=429)
    user = security.authenticate_user(username, password)
    if user is None:
        security.login_throttle.record_failure(ip)
        web_log.emit_request("login_failure", request, level="warn", status=401,
                             attempted_user=attempted, reason="invalid credentials")
        return render(request, "login.html",
                      {"error": "Invalid username or password."},
                      status_code=401)
    security.login_throttle.reset(ip)
    request.session.clear()
    request.session["user"] = user["username"]
    request.session["user_id"] = user["id"]
    request.session["role"] = user["role"]
    request.session["display_name"] = user["display_name"]
    request.session["user_epoch"] = str(user["session_epoch"])
    request.session["csrf_token"] = security.new_csrf_token()
    request.session["pw_epoch"] = security.password_epoch()
    web_log.emit_request("login_success", request, status=303, actor=user["username"],
                         role=user["role"])
    return RedirectResponse("/", status_code=303)


@router.post("/logout", dependencies=[Depends(csrf_protect)])
async def logout(request: Request) -> RedirectResponse:
    actor = request.session.get("user")
    request.session.clear()
    web_log.emit_request("logout", request, status=303, actor=actor)
    return RedirectResponse("/login", status_code=303)
