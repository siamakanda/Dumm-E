"""Login/logout routes (single operator, CSRF-protected, throttled)."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from webapp import security
from webapp.deps import csrf_protect, render

router = APIRouter()


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        first = forwarded.split(",", 1)[0].strip()
        if first:
            return first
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
    if security.login_throttle.is_blocked(ip):
        return render(request, "login.html",
                      {"error": "Too many failed attempts. Try again later."},
                      status_code=429)
    if not security.check_credentials(username, password):
        security.login_throttle.record_failure(ip)
        return render(request, "login.html",
                      {"error": "Invalid username or password."},
                      status_code=401)
    security.login_throttle.reset(ip)
    request.session.clear()
    request.session["user"] = str(username)
    request.session["csrf_token"] = security.new_csrf_token()
    return RedirectResponse("/", status_code=303)


@router.post("/logout", dependencies=[Depends(csrf_protect)])
async def logout(request: Request) -> RedirectResponse:
    request.session.clear()
    return RedirectResponse("/login", status_code=303)
