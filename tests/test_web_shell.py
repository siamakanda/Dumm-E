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
import jobs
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
    public = {"/login", "/healthz", "/health"}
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
    assert ("GET", "/settings") in checked
    assert ("POST", "/logout") in checked


def test_htmx_unauthenticated_gets_401_not_a_redirect(client):
    response = client.get("/settings", headers={"HX-Request": "true"})

    assert response.status_code == 401
    assert response.json()["detail"] == "authentication required"


# --- login / logout ---------------------------------------------------------

def test_login_then_system_page_then_logout(client):
    page = client.get("/login")
    assert page.status_code == 200
    assert "Sign in" in page.text

    _login(client)
    system = client.get("/settings")
    assert system.status_code == 200
    assert "System Health" in system.text and "Settings" in system.text

    token = _token(system.text)
    logout = client.post("/logout", data={"csrf_token": token})
    assert logout.status_code == 303
    assert logout.headers["location"] == "/login"
    assert client.get("/settings").status_code == 303


def test_wrong_credentials_are_rejected(client):
    page = client.get("/login")
    response = client.post("/login", data={
        "username": "admin", "password": "wrong", "csrf_token": _token(page.text)})

    assert response.status_code == 401
    assert "Invalid username or password" in response.text


# --- CSRF -------------------------------------------------------------------

def test_login_post_requires_a_csrf_token(client):
    assert client.post("/login", data={"username": "admin", "password": "s3cret"}).status_code == 403

    client.get("/login")
    bad = client.post("/login", data={"username": "admin", "password": "s3cret",
                                      "csrf_token": "wrong"})
    assert bad.status_code == 403


def test_logout_requires_a_csrf_token_but_accepts_the_header(client):
    _login(client)
    assert client.post("/logout").status_code == 403

    system = client.get("/settings")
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


def test_rotating_the_client_forwarded_prefix_does_not_evade_the_throttle(app, monkeypatch):
    """nginx appends the real peer, so only the right-most X-Forwarded-For entry is trusted."""
    now = [1000.0]
    monkeypatch.setattr(security.time, "monotonic", lambda: now[0])
    client = TestClient(app, follow_redirects=False)
    token = _token(client.get("/login").text)
    bad = {"username": "admin", "password": "wrong", "csrf_token": token}

    for index in range(5):
        headers = {"X-Forwarded-For": f"10.0.0.{index}, 198.51.100.7"}
        assert client.post("/login", data=bad, headers=headers).status_code == 401
    spoofed = client.post(
        "/login", data=bad, headers={"X-Forwarded-For": "10.0.0.99, 198.51.100.7"})
    assert spoofed.status_code == 429


# --- headers and escaping ---------------------------------------------------

def test_security_headers_are_on_every_response(client):
    for response in (client.get("/login"), client.get("/settings"), client.get("/healthz")):
        assert response.headers["content-security-policy"] == security.CSP
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["referrer-policy"] == "same-origin"


def test_authenticated_pages_are_not_cached(client):
    _login(client)

    assert client.get("/settings").headers["cache-control"] == "no-store"


def test_pages_have_no_inline_script_or_style(client):
    _login(client)
    for html in (client.get("/login").text, client.get("/settings").text):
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
    assert authed.status_code == 303 and authed.headers["location"] == "/settings"


def test_system_page_shows_a_fresh_worker(client):
    health.write_heartbeat(db.now_utc())
    _login(client)

    page = client.get("/settings")

    assert page.status_code == 200
    assert "Worker OK" in page.text
    assert "Worker not responding" not in page.text


def test_system_page_shows_system_health_card(client):
    _login(client)

    page = client.get("/settings")

    assert page.status_code == 200
    html = page.text
    assert "System Health" in html
    assert "Memory (RAM)" in html
    assert "Disk (Data Directory)" in html
    assert "Portal &amp; Trunks" in html
    assert "Portal API Health" in html


def test_diagnostics_page_shows_runtime_and_debug_cards(client):
    _login(client)

    page = client.get("/settings/diagnostics")

    assert page.status_code == 200
    html = page.text
    assert "System &amp; Diagnostics" in html
    assert "Host Health" in html
    assert "CPU Load" in html
    assert "Uptime" in html
    assert "Notifications" in html
    assert "Advanced Diagnostics" in html
    assert html.index("Host Health") < html.index("CPU Load")
    assert html.index("System &amp; Diagnostics</h2>") < html.index("<details")


def test_system_page_shows_the_worker_down_banner_when_stale(client):
    health.write_heartbeat("2020-01-01T00:00:00Z")
    _login(client)

    page = client.get("/settings")

    assert "Worker down" in page.text
    assert "Worker not responding" in page.text
    assert "approvals and activations will not run" in page.text


def test_unknown_page_renders_an_error_page(client):
    _login(client)

    response = client.get("/nope")

    assert response.status_code == 404
    assert "404" in response.text
    assert "Request ID" in response.text
    assert "Back to Dashboard" in response.text


def test_bad_csrf_renders_a_403_error_page(client):
    _login(client)

    response = client.post("/logout")

    assert response.status_code == 403
    assert "403" in response.text
    assert "CSRF validation failed" in response.text


def test_topbar_shows_utc_clock_and_explicit_sign_out(client):
    _login(client)

    html = client.get("/dashboard").text

    assert 'id="utc-clock"' in html
    assert 'data-server-epoch-ms="' in html
    assert re.search(r"\d{2} [A-Z][a-z]{2} \d{4} · \d{2}:\d{2}:\d{2} UTC", html)
    assert "Times in UTC" not in html
    assert 'class="account-identity"' in html
    assert '@admin &middot; Admin' in html
    assert 'class="button secondary sign-out-button"' in html
    assert ">Sign out</span>" in html
    assert 'aria-label="Sign out admin"' in html
    assert 'class="account-button"' not in html
    assert "account-chevron" not in html
    assert 'href="/dashboard"' in html and '>Dashboard</span>' in html
    assert 'href="/upload"' in html and '>Upload a Deck</span>' in html
    assert '>Queue</span>' not in html and '>Upload</span>' not in html


def test_upload_page_allows_adding_files_across_selections(client):
    _login(client)

    html = client.get("/upload").text
    assert 'id="files" name="files" type="file" multiple' in html
    assert ">Add files</span>" in html
    assert "You can add more files in another selection" in html
    root = pathlib.Path(__file__).parent.parent
    js = (root / "webapp/static/app.js").read_text(encoding="utf-8")
    assert "upload-files-changed" in js
    assert "supportsAssignment" in js and "selected.push(file)" in js
    assert "input.files = transfer.files" in js
    assert 'id="utc-clock"' in js or "getElementById(\"utc-clock\")" in js


def test_login_throttle_tracks_x_real_ip_when_the_proxy_sets_it(app, monkeypatch):
    now = [2000.0]
    monkeypatch.setattr(security.time, "monotonic", lambda: now[0])
    client = TestClient(app, follow_redirects=False)
    token = _token(client.get("/login").text)
    bad = {"username": "admin", "password": "wrong", "csrf_token": token}

    for _ in range(5):
        assert client.post("/login", data=bad,
                           headers={"X-Real-IP": "203.0.113.5"}).status_code == 401
    blocked = client.post("/login", data=bad, headers={"X-Real-IP": "203.0.113.5"})
    other = client.post("/login", data=bad, headers={"X-Real-IP": "203.0.113.6"})
    assert blocked.status_code == 429
    assert other.status_code == 401


def test_dashboard_is_trimmed_of_redundant_chrome(client):
    _login(client)
    jobs.create_job(status="needs_input")

    html = client.get("/dashboard").text

    assert "Operations / Rate decks" not in html
    assert "Review rate changes and manage what goes live" not in html
    assert "Last updated" not in html
    assert "Carrier rate deck" not in html
    assert "Page 1 of 1" not in html
    assert 'class="summary-grid"' in html
    assert "More filters" in html
    assert 'name="sort"' in html
    assert 'id="trunk"' not in html  # single/no-trunk selector is hidden
    assert 'class="topbar-avatar"' not in html


def test_settings_pages_are_split_and_own_their_forms(client):
    _login(client)

    overview = client.get("/settings").text
    diagnostics = client.get("/settings/diagnostics").text
    account = client.get("/settings/account").text
    users = client.get("/settings/users").text

    assert "System &amp; Diagnostics" not in overview
    assert "Dashboard Users" not in overview
    assert "Email Notifications" not in overview
    assert overview.count("Portal API Health") == 1
    assert "System &amp; Diagnostics" in diagnostics
    assert "Dashboard Password" not in diagnostics
    assert "Dashboard Password" in account
    assert 'class="advanced-panel password-details"' in account
    assert "<summary>Password Storage Details</summary>" in account
    assert "Dashboard Users" in users
    assert "Add User" in users


def test_settings_nav_links_sections(client):
    _login(client)
    html = client.get("/settings").text
    assert 'class="settings-nav"' in html
    for href in ("/settings", "/trunks", "/settings/users", "/settings/notifications",
                 "/learning", "/audit", "/settings/diagnostics", "/settings/account"):
        assert f'href="{href}"' in html
    assert 'href="/settings" aria-current="page"' in html
    operators = ("Users", "Notifications", "Diagnostics")
    for label in operators:
        assert f">{label}</a>" in html
    # Operator does not see Admin-only tabs.
    security.create_user("operator-nav", "operator-nav-pass-123", role="operator")
    other = TestClient(client.app, follow_redirects=False)
    login = other.get("/login")
    token = _token(login.text)
    assert other.post("/login", data={"username": "operator-nav",
                                      "password": "operator-nav-pass-123",
                                      "csrf_token": token}).status_code == 303
    operator_html = other.get("/settings").text
    for label in operators:
        assert f">{label}</a>" not in operator_html
    assert 'href="/settings/account"' in operator_html


def test_default_schedule_helper_uses_future_effective_date_or_now_plus_five():
    import datetime as dt
    from webapp.routes.job_context import _default_schedule_values

    now = dt.datetime(2026, 12, 23, 12, 0, tzinfo=dt.timezone.utc)
    assert _default_schedule_values("2099-06-01", now) == ("2099-06-01", "00:00")
    assert _default_schedule_values("2020-01-01", now) == ("2026-12-23", "12:05")
    assert _default_schedule_values(None, now) == ("2026-12-23", "12:05")
