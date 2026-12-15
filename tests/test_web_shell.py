"""D0 web shell: auth coverage, CSRF, login throttle, headers, system page."""
import pathlib
import re
import sys

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import config
import db
import health
from webapp import security
from webapp.app import create_app

PASSWORD_HASH = security.hash_password("s3cret")
TOKEN_RE = re.compile(r'name="csrf_token" value="([^"]+)"')


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setattr(config, "WEB_USERNAME", "admin")
    monkeypatch.setattr(config, "WEB_PASSWORD_HASH", PASSWORD_HASH)
    monkeypatch.setattr(config, "WEB_SECRET_KEY", "test-secret-key")
    monkeypatch.setattr(config, "WEB_COOKIE_SECURE", False)
    monkeypatch.setattr(security, "login_throttle", security.LoginThrottle())
    return create_app()


@pytest.fixture
def client(app):
    return TestClient(app, follow_redirects=False)


def _token(html: str) -> str:
    match = TOKEN_RE.search(html)
    assert match, "no csrf_token field in the page"
    return match.group(1)


def _login(client) -> None:
    page = client.get("/login")
    response = client.post("/login", data={
        "username": "admin", "password": "s3cret", "csrf_token": _token(page.text)})
    assert response.status_code == 303


# --- auth coverage ----------------------------------------------------------

def _iter_routes(app):
    """Flatten FastAPI's included-router wrappers into real APIRoutes."""
    for route in app.routes:
        router = getattr(route, "original_router", None)
        if router is not None:
            yield from router.routes
        else:
            yield route


def test_every_non_public_route_requires_auth(app, client):
    public = {"/login", "/healthz"}
    checked = []
    for route in _iter_routes(app):
        path = getattr(route, "path", None)
        methods = getattr(route, "methods", None)
        if not path or not methods or path in public or path.startswith("/static"):
            continue
        for method in methods:
            if method == "HEAD":
                continue
            response = client.request(method, path, follow_redirects=False)
            assert response.status_code in (302, 303, 307, 401), (method, path)
            checked.append((method, path))
    assert ("GET", "/system") in checked
    assert ("POST", "/logout") in checked


def test_htmx_unauthenticated_gets_401_not_a_redirect(client):
    response = client.get("/system", headers={"HX-Request": "true"})

    assert response.status_code == 401
    assert response.json()["detail"] == "authentication required"


# --- login / logout ---------------------------------------------------------

def test_login_then_system_page_then_logout(client):
    page = client.get("/login")
    assert page.status_code == 200
    assert "Sign in" in page.text

    _login(client)
    system = client.get("/system")
    assert system.status_code == 200
    assert "System" in system.text

    token = _token(system.text)
    logout = client.post("/logout", data={"csrf_token": token})
    assert logout.status_code == 303
    assert logout.headers["location"] == "/login"
    assert client.get("/system").status_code == 303


def test_wrong_credentials_are_rejected(client):
    page = client.get("/login")
    response = client.post("/login", data={
        "username": "admin", "password": "wrong", "csrf_token": _token(page.text)})

    assert response.status_code == 401
    assert "Invalid username or password" in response.text


# --- CSRF -------------------------------------------------------------------

def test_login_post_requires_a_csrf_token(client):
    assert client.post("/login", data={"username": "admin", "password": "s3cret"}).status_code == 403

    page = client.get("/login")
    bad = client.post("/login", data={"username": "admin", "password": "s3cret",
                                      "csrf_token": "wrong"})
    assert bad.status_code == 403


def test_logout_requires_a_csrf_token_but_accepts_the_header(client):
    _login(client)
    assert client.post("/logout").status_code == 403

    system = client.get("/system")
    token = _token(system.text)
    ok = client.post("/logout", headers={"X-CSRF-Token": token})
    assert ok.status_code == 303


# --- throttle ---------------------------------------------------------------

def test_sixth_failed_login_is_throttled_and_the_window_expires(app, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(security.time, "monotonic", lambda: now[0])
    client = TestClient(app, follow_redirects=False)
    page = client.get("/login")
    token = _token(page.text)
    bad = {"username": "admin", "password": "wrong", "csrf_token": token}

    for _ in range(5):
        assert client.post("/login", data=bad).status_code == 401
    assert client.post("/login", data=bad).status_code == 429

    now[0] += 15 * 60 + 1
    good = {"username": "admin", "password": "s3cret", "csrf_token": token}
    assert client.post("/login", data=good).status_code == 303


# --- headers and escaping ---------------------------------------------------

def test_security_headers_are_on_every_response(client):
    for response in (client.get("/login"), client.get("/system"), client.get("/healthz")):
        assert response.headers["content-security-policy"] == security.CSP
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["referrer-policy"] == "same-origin"


def test_authenticated_pages_are_not_cached(client):
    _login(client)

    assert client.get("/system").headers["cache-control"] == "no-store"


def test_pages_have_no_inline_script_or_style(client):
    _login(client)
    for html in (client.get("/login").text, client.get("/system").text):
        assert not re.search(r"<script(?![^>]*\bsrc=)", html)
        assert not re.search(r"\sstyle=", html)
        assert not re.search(r"\son[a-z]+\s*=", html)


# --- public + system --------------------------------------------------------

def test_healthz_is_public(client):
    response = client.get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_root_redirects_to_system(client):
    unauth = client.get("/", follow_redirects=False)
    assert unauth.status_code == 303 and unauth.headers["location"] == "/login"

    _login(client)
    authed = client.get("/", follow_redirects=False)
    assert authed.status_code == 303 and authed.headers["location"] == "/system"


def test_system_page_shows_a_fresh_worker(client):
    health.write_heartbeat(db.now_utc())
    _login(client)

    page = client.get("/system")

    assert page.status_code == 200
    assert "Worker OK" in page.text
    assert "Worker not responding" not in page.text


def test_system_page_shows_the_worker_down_banner_when_stale(client):
    health.write_heartbeat("2020-01-01T00:00:00Z")
    _login(client)

    page = client.get("/system")

    assert "Worker down" in page.text
    assert "Worker not responding" in page.text
    assert "Approvals and activations will not run" in page.text


def test_unknown_page_renders_an_error_page(client):
    _login(client)

    response = client.get("/nope")

    assert response.status_code == 404
    assert "404" in response.text
    assert "Request ID" in response.text


def test_bad_csrf_renders_a_403_error_page(client):
    _login(client)

    response = client.post("/logout")

    assert response.status_code == 403
    assert "403" in response.text
    assert "CSRF validation failed" in response.text
