"""The dashboard FastAPI app factory (DASHBOARD_PLAN D0).

Middleware order matters: Security headers wraps Session, which wraps Auth, so every response
(including auth redirects) gets headers, and auth can read ``request.session``.
"""
from __future__ import annotations

import datetime as dt
import secrets
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.responses import RedirectResponse

import config
from webapp import security
from webapp.deps import render
from webapp.routes import audit as audit_routes
from webapp.routes import auth as auth_routes
from webapp.routes import jobs as jobs_routes
from webapp.routes import learning as learning_routes
from webapp.routes import queue as queue_routes
from webapp.routes import system as system_routes
from webapp.routes import trunks as trunks_routes
from webapp.routes import upload as upload_routes

BASE_DIR = Path(__file__).resolve().parent
PUBLIC_PATHS = {"/login", "/healthz"}
SESSION_MAX_AGE = 12 * 3600


class AuthMiddleware(BaseHTTPMiddleware):
    """Every route except the public allowlist requires a signed-in session."""

    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if path in PUBLIC_PATHS or path.startswith("/static/"):
            return await call_next(request)
        if not request.session.get("user"):
            if request.headers.get("HX-Request") == "true":
                return JSONResponse({"detail": "authentication required"}, status_code=401)
            return RedirectResponse("/login", status_code=303)
        return await call_next(request)


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        for name, value in security.SECURITY_HEADERS.items():
            if name not in response.headers:
                response.headers[name] = value
        if not request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-store"
        return response


def _utc_filter(value) -> str:
    if not value:
        return "—"
    text = str(value)
    try:
        moment = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text
    if moment.tzinfo is not None:
        moment = moment.astimezone(dt.timezone.utc)
    return moment.strftime("%Y-%m-%d %H:%M UTC")


def _bytesize_filter(value) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    for unit in ("B", "KB", "MB", "GB"):
        if number < 1024 or unit == "GB":
            return f"{number:.0f} {unit}" if unit == "B" else f"{number:.1f} {unit}"
        number /= 1024
    return f"{number:.1f} GB"


def create_app() -> FastAPI:
    app = FastAPI(title="Dumm-E Dashboard", docs_url=None, redoc_url=None,
                  openapi_url=None)
    templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
    templates.env.filters["utc"] = _utc_filter
    templates.env.filters["bytesize"] = _bytesize_filter
    app.state.templates = templates
    app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
    app.include_router(auth_routes.router)
    app.include_router(system_routes.router)
    app.include_router(queue_routes.router)
    app.include_router(upload_routes.router)
    app.include_router(trunks_routes.router)
    app.include_router(jobs_routes.router)
    app.include_router(learning_routes.router)
    app.include_router(audit_routes.router)

    # add_middleware inserts at the front: build order is right-to-left -> auth inner,
    # session middle, security outermost.
    app.add_middleware(AuthMiddleware)
    app.add_middleware(
        SessionMiddleware,
        secret_key=config.WEB_SECRET_KEY or "dev-insecure-secret-change-me",
        session_cookie="dumme_session",
        max_age=SESSION_MAX_AGE,
        same_site="strict",
        https_only=bool(config.WEB_COOKIE_SECURE),
    )
    app.add_middleware(SecurityHeadersMiddleware)

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException):
        if request.headers.get("HX-Request") == "true":
            return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
        return render(request, "error.html", {
            "status": exc.status_code,
            "message": exc.detail,
            "request_id": secrets.token_hex(4),
        }, status_code=exc.status_code)

    @app.exception_handler(Exception)
    async def _server_error(request: Request, _exc: Exception):
        return render(request, "error.html", {
            "status": 500,
            "message": "Internal server error",
            "request_id": secrets.token_hex(4),
        }, status_code=500)

    return app


app = create_app()
