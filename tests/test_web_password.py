"""Settings password change: verification, validation, persistence and auditing."""
import json
import pathlib
import re
import sys

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import admin_audit
import config
from webapp import security
from webapp.app import create_app

CURRENT_PASSWORD = "current-pass-123"
NEW_PASSWORD = "new-password-456"
PASSWORD_HASH = security.hash_password(CURRENT_PASSWORD)
TOKEN_RE = re.compile(r'name="csrf_token" value="([^"]+)"')


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setattr(config, "WEB_USERNAME", "admin")
    monkeypatch.setattr(config, "WEB_PASSWORD_HASH", PASSWORD_HASH)
    monkeypatch.setattr(config, "WEB_SECRET_KEY", "test-secret-key")
    monkeypatch.setattr(config, "WEB_COOKIE_SECURE", False)
    monkeypatch.setattr(security, "login_throttle", security.LoginThrottle())
    monkeypatch.setattr(security, "password_throttle", security.LoginThrottle())
    return create_app()


@pytest.fixture
def client(app):
    return TestClient(app, follow_redirects=False)


def _token(html: str) -> str:
    match = TOKEN_RE.search(html)
    assert match, "no csrf_token in page"
    return match.group(1)


def _login(client, password: str = CURRENT_PASSWORD) -> None:
    page = client.get("/login")
    response = client.post("/login", data={
        "username": "admin", "password": password, "csrf_token": _token(page.text)})
    assert response.status_code == 303


def _change(client, *, current: str = CURRENT_PASSWORD, new: str = NEW_PASSWORD,
            confirm: str | None = None, headers: dict | None = None):
    page = client.get("/settings/account")
    return client.post("/settings/account", data={
        "csrf_token": _token(page.text), "current_password": current,
        "new_password": new, "confirm_password": new if confirm is None else confirm,
    }, headers=headers or {})


def _web_raw() -> str:
    path = pathlib.Path(config.WEB_LOG)
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def test_account_page_shows_password_change_card(client):
    _login(client)

    page = client.get("/settings/account")

    assert page.status_code == 200
    html = page.text
    assert "Dashboard Password" in html
    assert "My Account" in html
    assert 'action="/settings/account"' in html
    for field in ("current_password", "new_password", "confirm_password"):
        assert f'name="{field}"' in html
    assert "At least 12 characters" in html
    assert "Update Password" in html
    assert html.index('action="/settings/account"') < html.index(
        '<details class="advanced-panel password-details"')
    assert "<summary>Password Storage Details</summary>" in html


def test_change_password_updates_login_and_leaves_env_untouched(client):
    env = pathlib.Path(config.ENV_FILE)
    env.write_text("WEB_PASSWORD_HASH=original\nOTHER=1\n", encoding="utf-8")
    before = env.read_text(encoding="utf-8")
    _login(client)

    response = _change(client)

    assert response.status_code == 303
    assert response.headers["location"] == "/settings/account?notice=password_changed"
    notice = client.get("/settings/account?notice=password_changed")
    assert notice.status_code == 200
    assert "Dashboard password updated" in notice.text

    assert env.read_text(encoding="utf-8") == before
    assert config.WEB_PASSWORD_HASH == PASSWORD_HASH
    active = security.active_password_hash()
    assert security.verify_password(NEW_PASSWORD, active) is True
    assert security.verify_password(CURRENT_PASSWORD, active) is False

    # A fresh app instance (restart) still accepts the new password, not the old one.
    fresh = TestClient(create_app(), follow_redirects=False)
    login_page = fresh.get("/login")
    old_attempt = fresh.post("/login", data={
        "username": "admin", "password": CURRENT_PASSWORD,
        "csrf_token": _token(login_page.text)})
    assert old_attempt.status_code == 401
    login_page = fresh.get("/login")
    new_login = fresh.post("/login", data={
        "username": "admin", "password": NEW_PASSWORD,
        "csrf_token": _token(login_page.text)})
    assert new_login.status_code == 303

    raw = _web_raw()
    assert "password_changed" in raw
    assert NEW_PASSWORD not in raw and CURRENT_PASSWORD not in raw
    events = [row for row in admin_audit.records()
              if row.get("event") == "dashboard_password_changed"]
    assert events and events[-1]["actor"] == "admin"


def test_change_password_requires_the_correct_current_password(client):
    _login(client)

    response = _change(client, current="not-the-current-password")

    assert response.status_code == 400
    assert "Current password is incorrect" in response.text
    active = security.active_password_hash()
    assert security.verify_password(CURRENT_PASSWORD, active) is True
    raw = _web_raw()
    assert "password_change_failed" in raw
    assert "not-the-current-password" not in raw


@pytest.mark.parametrize("new,confirm,expected", [
    (NEW_PASSWORD, "different-password-789", "do not match"),
    ("short", "short", "at least 12 characters"),
    (CURRENT_PASSWORD, CURRENT_PASSWORD, "different from the current password"),
    ("   ", "   ", "Enter a new password"),
])
def test_new_password_validation_errors_leave_password_unchanged(client, new, confirm,
                                                                 expected):
    _login(client)

    response = _change(client, new=new, confirm=confirm)

    assert response.status_code == 400
    assert expected in response.text
    assert security.verify_password(CURRENT_PASSWORD,
                                    security.active_password_hash()) is True


def test_password_change_requires_auth_and_csrf(client):
    unauth = client.post("/settings/account", data={
        "current_password": CURRENT_PASSWORD, "new_password": NEW_PASSWORD,
        "confirm_password": NEW_PASSWORD})
    assert unauth.status_code in (302, 303)

    _login(client)
    missing_csrf = client.post("/settings/account", data={
        "current_password": CURRENT_PASSWORD, "new_password": NEW_PASSWORD,
        "confirm_password": NEW_PASSWORD})
    assert missing_csrf.status_code == 403


def test_repeated_wrong_current_passwords_are_throttled(client):
    _login(client)

    for _ in range(5):
        response = _change(client, current="wrong-current-password")
        assert response.status_code == 400
    blocked = _change(client, current="wrong-current-password")
    assert blocked.status_code == 429
    assert "Too many failed attempts" in blocked.text
    assert security.verify_password(CURRENT_PASSWORD,
                                    security.active_password_hash()) is True
    assert any(row.get("event") == "password_change_throttled"
               for row in map(json.loads, [line for line in _web_raw().splitlines()
                                           if line.strip()]))


def test_password_hash_fails_closed_when_the_store_errors(monkeypatch):
    import db

    def broken_connect(*_args, **_kwargs):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(db, "connect", broken_connect)
    assert security.active_password_hash() == ""
    assert security.check_credentials("admin", CURRENT_PASSWORD) is False

    class BrokenConn:
        def execute(self, *_args, **_kwargs):
            raise RuntimeError("settings unreadable")

        def close(self):
            pass

    monkeypatch.setattr(db, "connect", lambda *_a, **_k: BrokenConn())
    assert security.active_password_hash() == ""
    assert security.check_credentials("admin", CURRENT_PASSWORD) is False


def test_changing_password_signs_out_other_sessions(app):
    first = TestClient(app, follow_redirects=False)
    second = TestClient(app, follow_redirects=False)
    _login(first)
    _login(second)
    assert second.get("/settings").status_code == 200

    response = _change(first)
    assert response.status_code == 303
    assert first.get("/settings").status_code == 200

    stale = second.get("/settings")
    assert stale.status_code == 303
    assert stale.headers["location"] == "/login"
    htmx = second.get("/settings", headers={"HX-Request": "true"})
    assert htmx.status_code == 401

    _login(second, NEW_PASSWORD)
    assert second.get("/settings").status_code == 200
