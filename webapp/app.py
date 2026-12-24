"""The dashboard FastAPI app factory (DASHBOARD_PLAN D0).

Middleware order matters: Security headers wraps Session, which wraps Auth, so every response
(including auth redirects) gets headers, and auth can read ``request.session``.
"""
from __future__ import annotations

import datetime as dt
import secrets
from decimal import Decimal, InvalidOperation
import time
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.routing import Match
from starlette.responses import RedirectResponse

import config
import prefixes
import ui
import web_log
from webapp import security
from webapp.deps import render
from webapp.routes import audit as audit_routes
from webapp.routes import auth as auth_routes
from webapp.routes import jobs as jobs_routes
from webapp.routes import learning as learning_routes
from webapp.routes import notifications as notification_routes
from webapp.routes import queue as queue_routes
from webapp.routes import schedule as schedule_routes
from webapp.routes import settings as settings_routes
from webapp.routes import trunks as trunks_routes
from webapp.routes import upload as upload_routes
from webapp.routes import users as user_routes

BASE_DIR = Path(__file__).resolve().parent
PUBLIC_PATHS = {"/login", "/healthz", "/health"}
# Account routes an operator may call even if a future read-only role is added.
SELF_SERVICE_PATHS = frozenset({"/logout", "/settings/account", "/system/password"})
SESSION_MAX_AGE = 12 * 3600


class AuthMiddleware(BaseHTTPMiddleware):
    """Every route except the public allowlist requires a signed-in session."""

    @staticmethod
    def _route_exists(request: Request) -> bool:
        for route in request.app.routes:
            try:
                match, _child = route.matches(request.scope)
            except Exception:  # noqa: BLE001 - an odd mount must not break auth
                continue
            if match in (Match.FULL, Match.PARTIAL):
                return True
        return False

    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if path in PUBLIC_PATHS or path.startswith("/static/"):
            return await call_next(request)
        if not request.session.get("user"):
            if not self._route_exists(request):
                return JSONResponse({"detail": "Not Found"}, status_code=404)
            if request.headers.get("HX-Request") == "true":
                return JSONResponse({"detail": "authentication required"}, status_code=401)
            return RedirectResponse("/login", status_code=303)
        user = security.verify_user_session(
            request.session.get("user_id"), request.session.get("user_epoch"))
        if user is None:
            request.session.clear()
            if request.headers.get("HX-Request") == "true":
                return JSONResponse({"detail": "authentication required"}, status_code=401)
            return RedirectResponse("/login", status_code=303)
        request.session["user"] = user["username"]
        request.session["role"] = user["role"]
        request.session["display_name"] = user["display_name"]
        if (user["role"] not in security.WRITE_ROLES
                and request.method.upper() in {"POST", "PUT", "PATCH", "DELETE"}
                and path not in SELF_SERVICE_PATHS):
            return JSONResponse({"detail": "This account cannot modify the dashboard"},
                                status_code=403)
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


class RequestLogMiddleware(BaseHTTPMiddleware):
    """Attach a request id and write structured web/security events to ``logs/web.jsonl``.

    Logs mutations (POST/PUT/PATCH/DELETE) and every 4xx/5xx response with actor, trusted client
    IP, path, status and latency. Unhandled exceptions are logged with a redacted traceback
    against the same request id shown on the error page, then re-raised.
    """

    async def dispatch(self, request: Request, call_next):
        request_id = secrets.token_hex(4)
        try:
            request.state.request_id = request_id
        except Exception:  # noqa: BLE001
            pass
        before_actor = None
        try:
            before_actor = request.session.get("user")
        except Exception:  # noqa: BLE001
            pass

        def _emit(event: str, *, level: str = "info", **fields) -> None:
            meta = web_log.request_metadata(request)
            if not meta.get("actor") and before_actor:
                meta["actor"] = before_actor
            meta.update({key: value for key, value in fields.items() if value is not None})
            web_log.emit(event, level=level, **meta)

        started = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception as exc:  # noqa: BLE001 - log then let FastAPI render the 500 page
            latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
            try:
                _emit("server_error", level="error", status=500,
                      latency_ms=latency_ms,
                      error=web_log.redact(f"{type(exc).__name__}: {exc}"),
                      traceback=web_log.format_exception(exc))
                request.state.server_error_logged = True
            except Exception:  # noqa: BLE001 - logging must never hide the error
                pass
            raise
        latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
        try:
            response.headers.setdefault("X-Request-ID", request_id)
            path = request.url.path
            if not path.startswith("/static/"):
                status = response.status_code
                method = request.method.upper()
                if status >= 400:
                    _emit("request_error", level="error" if status >= 500 else "warn",
                          status=status, latency_ms=latency_ms)
                elif method in {"POST", "PUT", "PATCH", "DELETE"}:
                    _emit("mutation", level="info", status=status,
                          latency_ms=latency_ms)
        except Exception:  # noqa: BLE001 - logging must never break a response
            pass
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


def _short_date_filter(value) -> str:
    if not value:
        return "—"
    text = str(value)
    try:
        moment = dt.datetime.strptime(text, "%Y-%m-%d")
    except ValueError:
        try:
            moment = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return text
    return f"{moment.day:02d} {moment.strftime('%b')} {moment.year}"


def _short_datetime_filter(value) -> str:
    if not value:
        return "—"
    text = str(value)
    try:
        moment = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text
    if moment.tzinfo is not None:
        moment = moment.astimezone(dt.timezone.utc)
    return f"{moment.day:02d} {moment.strftime('%b')} · {moment.strftime('%H:%M')}"


def _utc_short_filter(value) -> str:
    if not value:
        return "—"
    text = str(value)
    try:
        moment = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text
    if moment.tzinfo is not None:
        moment = moment.astimezone(dt.timezone.utc)
    return f"{moment.day:02d} {moment.strftime('%b %Y')} · {moment.strftime('%H:%M')}"


def _signed_pct_filter(value) -> str:
    if value is None or str(value).strip() == "":
        return "—"
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return str(value)
    if number == 0:
        return "0.00%"
    if number > 0:
        return f"+{number:.2f}%"
    return f"-{abs(number):.2f}%"


def _rate_display_filter(value) -> str:
    """Render a rate with at least six decimals so Current/New columns line up."""
    if value is None or str(value).strip() == "":
        return "—"
    text = str(value).strip()
    try:
        number = Decimal(text)
    except (InvalidOperation, ValueError):
        return text
    if not number.is_finite():
        return text
    exponent = number.as_tuple().exponent
    places = max(6, -exponent if isinstance(exponent, int) and exponent < 0 else 0)
    return f"{number:.{places}f}"


_FINDING_TITLES = {
    "prefix_length": "Prefix length",
    "high_rate": "High rate",
    "missing_effective_date": "Missing effective date",
    "partial_effective_date": "Partial effective date",
    "past_effective_date": "Past effective date",
}


def _finding_title_filter(code) -> str:
    text = str(code or "").strip()
    if text in _FINDING_TITLES:
        return _FINDING_TITLES[text]
    return text.replace("_", " ").capitalize() if text else "Finding"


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


def _session_secret() -> str:
    """The session-signing secret, refusing to start with a known/empty one.

    A signed cookie is the whole login for a single operator. A hard-coded fallback would let
    anyone who has read the source mint an admin session, so a missing ``WEB_SECRET_KEY`` is a
    startup error instead.
    """
    secret = str(config.WEB_SECRET_KEY or "").strip()
    if not secret:
        raise RuntimeError(
            "WEB_SECRET_KEY is not set - add a random value to .env "
            "(e.g. python -c \"import secrets; print(secrets.token_hex(32))\"). "
            "Refusing to start with a forgeable session cookie.")
    return secret


def create_app() -> FastAPI:
    config.ensure_directories()
    app = FastAPI(title="Dumm-E Dashboard", docs_url=None, redoc_url=None,
                  openapi_url=None)
    templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
    templates.env.filters["utc"] = _utc_filter
    templates.env.filters["short_date"] = _short_date_filter
    templates.env.filters["short_datetime"] = _short_datetime_filter
    templates.env.filters["utc_short"] = _utc_short_filter
    templates.env.filters["bytesize"] = _bytesize_filter
    templates.env.filters["prefix_parts"] = prefixes.split_prefix
    templates.env.filters["signed_pct"] = _signed_pct_filter
    templates.env.filters["rate_display"] = _rate_display_filter
    templates.env.filters["finding_title"] = _finding_title_filter
    static_dir = BASE_DIR / "static"
    try:
        static_files = [static_dir / "app.js", static_dir / "htmx.min.js",
                        *sorted((static_dir / "css").glob("*.css"))]
        static_stamp = max(int(path.stat().st_mtime) for path in static_files)
        asset_version = f"{ui.APP_VERSION}-{static_stamp}"
    except OSError:
        asset_version = ui.APP_VERSION
    templates.env.globals["asset_version"] = asset_version
    app.state.templates = templates
    app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
    app.include_router(auth_routes.router)
    app.include_router(settings_routes.router)
    app.include_router(user_routes.router)
    app.include_router(notification_routes.router)
    app.include_router(queue_routes.router)
    app.include_router(schedule_routes.router)
    app.include_router(upload_routes.router)
    app.include_router(trunks_routes.router)
    app.include_router(jobs_routes.router)
    app.include_router(learning_routes.router)
    app.include_router(audit_routes.router)

    # add_middleware inserts at the front: build order is right-to-left -> auth inner,
    # request logging inside session, session inside security headers.
    app.add_middleware(AuthMiddleware)
    app.add_middleware(RequestLogMiddleware)
    app.add_middleware(
        SessionMiddleware,
        secret_key=_session_secret(),
        session_cookie="dumme_session",
        max_age=SESSION_MAX_AGE,
        same_site="strict",
        https_only=bool(bool(config.WEB_COOKIE_SECURE)),
    )
    app.add_middleware(SecurityHeadersMiddleware)

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException):
        request_id = getattr(request.state, "request_id", None) or secrets.token_hex(4)
        if request.headers.get("HX-Request") == "true":
            response = JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
        else:
            response = render(request, "error.html", {
                "status": exc.status_code,
                "message": exc.detail,
                "request_id": request_id,
            }, status_code=exc.status_code)
        response.headers.setdefault("X-Request-ID", request_id)
        return response

    @app.exception_handler(Exception)
    async def _server_error(request: Request, exc: Exception):
        request_id = getattr(request.state, "request_id", None) or secrets.token_hex(4)
        if not getattr(request.state, "server_error_logged", False):
            try:
                web_log.emit_request(
                    "server_error", request, level="error", status=500,
                    error=web_log.redact(f"{type(exc).__name__}: {exc}"),
                    traceback=web_log.format_exception(exc))
                request.state.server_error_logged = True
            except Exception:  # noqa: BLE001 - logging must never mask the error page
                pass
        response = render(request, "error.html", {
            "status": 500,
            "message": "Internal server error",
            "request_id": request_id,
        }, status_code=500)
        response.headers.setdefault("X-Request-ID", request_id)
        return response

    return app


app = create_app()
