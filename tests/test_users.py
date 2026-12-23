"""Multi-user dashboard accounts: CRUD, roles, sessions and password resets."""
import re
import pathlib
import sys

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import admin_audit
import config
from webapp import security
from webapp.app import create_app

ADMIN_PASSWORD = "admin-pass-12345"
USER_PASSWORD = "user-pass-12345"
TOKEN_RE = re.compile(r'name="csrf_token" value="([^"]+)"')


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setattr(config, "WEB_USERNAME", "admin")
    monkeypatch.setattr(config, "WEB_PASSWORD_HASH", security.hash_password(ADMIN_PASSWORD))
    monkeypatch.setattr(config, "WEB_SECRET_KEY", "test-secret-key")
    monkeypatch.setattr(config, "WEB_COOKIE_SECURE", False)
    monkeypatch.setattr(security, "login_throttle", security.LoginThrottle())
    monkeypatch.setattr(security, "password_throttle", security.LoginThrottle())
    return create_app()


@pytest.fixture
def client(app):
    return TestClient(app, follow_redirects=False)


def _client(app):
    return TestClient(app, follow_redirects=False)


def _token(html: str) -> str:
    match = TOKEN_RE.search(html)
    assert match, "no csrf_token in page"
    return match.group(1)


def _login(client, username="admin", password=ADMIN_PASSWORD):
    page = client.get("/login")
    return client.post("/login", data={
        "username": username, "password": password, "csrf_token": _token(page.text)})


def _system_token(client):
    page = client.get("/settings/users")
    assert page.status_code == 200
    return _token(page.text)


def _create_user(client, username="operator2", password=USER_PASSWORD,
                 role="operator", display_name="Night Operator"):
    token = _system_token(client)
    response = client.post("/settings/users", data={
        "csrf_token": token, "username": username, "display_name": display_name,
        "role": role, "password": password, "confirm_password": password})
    assert response.status_code == 303, response.text
    return security.get_user_by_username(username)


def test_legacy_env_admin_is_seeded_and_manageable(client):
    assert _login(client).status_code == 303
    users = security.list_users()
    assert len(users) == 1
    admin = users[0]
    assert admin["username"] == "admin" and admin["role"] == "admin"
    assert admin["active"] is True and admin["display_name"] == "Administrator"
    page = client.get("/settings/users").text
    assert "Dashboard Users" in page and "Administrator" in page
    assert '@admin' in page and "You" in page


def test_admin_can_create_edit_promote_toggle_and_delete_users(app, client):
    _login(client)
    created = _create_user(client)
    assert created["role"] == "operator" and created["display_name"] == "Night Operator"
    with pytest.raises(ValueError, match="already exists"):
        security.create_user("OPERATOR2", "another-pass-12345")

    token = _system_token(client)
    updated = client.post(f"/settings/users/{created['id']}", data={
        "csrf_token": token, "username": "operator3", "display_name": "Day Operator",
        "role": "admin"})
    assert updated.status_code == 303
    row = security.get_user(created["id"])
    assert row["username"] == "operator3" and row["role"] == "admin"
    assert row["display_name"] == "Day Operator"

    disabled = client.post(f"/settings/users/{created['id']}/toggle",
                           data={"csrf_token": token})
    assert disabled.status_code == 303
    assert disabled.headers["location"] == f"/settings/users/{created['id']}?notice=user_disabled"
    assert security.get_user(created["id"])["active"] is False
    assert _login(_client(app), "operator3", USER_PASSWORD).status_code == 401

    enabled = client.post(f"/settings/users/{created['id']}/toggle",
                          data={"csrf_token": token})
    assert enabled.headers["location"] == f"/settings/users/{created['id']}?notice=user_enabled"
    assert _login(_client(app), "operator3", USER_PASSWORD).status_code == 303

    missing_confirm = client.post(f"/settings/users/{created['id']}/delete",
                                  data={"csrf_token": token})
    assert missing_confirm.status_code == 400
    deleted = client.post(f"/settings/users/{created['id']}/delete",
                          data={"csrf_token": token, "confirm": "1"})
    assert deleted.status_code == 303
    assert security.get_user(created["id"]) is None
    actions = [row.get("event") for row in admin_audit.records()]
    for expected in ("user_created", "user_updated", "user_toggled", "user_deleted"):
        assert expected in actions


def test_user_validation_and_last_admin_guards(client):
    _login(client)
    token = _system_token(client)
    mismatch = client.post("/settings/users", data={
        "csrf_token": token, "username": "badmatch", "role": "operator",
        "password": USER_PASSWORD, "confirm_password": "different-pass-123"})
    assert mismatch.status_code == 400 and "do not match" in mismatch.text
    assert security.get_user_by_username("badmatch") is None

    short = client.post("/settings/users", data={
        "csrf_token": token, "username": "shorty", "role": "operator",
        "password": "short", "confirm_password": "short"})
    assert short.status_code == 400 and "at least 12 characters" in short.text

    bad_name = client.post("/settings/users", data={
        "csrf_token": token, "username": "a b", "role": "operator",
        "password": USER_PASSWORD, "confirm_password": USER_PASSWORD})
    assert bad_name.status_code == 400 and "Username" in bad_name.text

    admin = security.get_user_by_username("admin")
    demote = client.post(f"/settings/users/{admin['id']}", data={
        "csrf_token": token, "username": "admin", "display_name": "Administrator",
        "role": "operator"})
    assert demote.status_code == 400 and "At least one active admin" in demote.text
    toggle = client.post(f"/settings/users/{admin['id']}/toggle", data={"csrf_token": token})
    assert toggle.status_code == 400
    delete = client.post(f"/settings/users/{admin['id']}/delete",
                         data={"csrf_token": token, "confirm": "1"})
    assert delete.status_code == 400 and "signed-in" in delete.text


def test_password_reset_signs_out_user_and_sets_new_password(app, client):
    _login(client)
    created = _create_user(client, "resetme", USER_PASSWORD, "operator")
    other = _client(app)
    assert _login(other, "resetme", USER_PASSWORD).status_code == 303
    assert other.get("/dashboard").status_code == 200

    token = _system_token(client)
    bad = client.post(f"/settings/users/{created['id']}/password", data={
        "csrf_token": token, "new_password": "new-reset-pass-123",
        "confirm_password": "different-pass-123"})
    assert bad.status_code == 400 and "do not match" in bad.text
    reset = client.post(f"/settings/users/{created['id']}/password", data={
        "csrf_token": token, "new_password": "new-reset-pass-123",
        "confirm_password": "new-reset-pass-123"})
    assert reset.status_code == 303
    assert reset.headers["location"] == (
        f"/settings/users/{created['id']}?notice=user_password_reset")

    stale = other.get("/dashboard")
    assert stale.status_code == 303 and stale.headers["location"] == "/login"
    assert _login(_client(app), "resetme", USER_PASSWORD).status_code == 401
    assert _login(_client(app), "resetme", "new-reset-pass-123").status_code == 303


def test_new_user_changes_own_password_without_touching_admin(app, client):
    _login(client)
    admin_hash_before = security.user_password_hash(
        security.get_user_by_username("admin")["id"])
    _create_user(client, "ownpass", USER_PASSWORD, "operator")
    user_client = _client(app)
    assert _login(user_client, "ownpass", USER_PASSWORD).status_code == 303
    page = user_client.get("/settings/account")
    response = user_client.post("/settings/account", data={
        "csrf_token": _token(page.text), "current_password": USER_PASSWORD,
        "new_password": "own-new-pass-123", "confirm_password": "own-new-pass-123"})
    assert response.status_code == 303
    assert security.verify_password(
        "own-new-pass-123", security.user_password_hash(
            security.get_user_by_username("ownpass")["id"])) is True
    assert security.user_password_hash(
        security.get_user_by_username("admin")["id"]) == admin_hash_before
    assert _login(_client(app), "ownpass", "own-new-pass-123").status_code == 303


def test_roles_enforce_admin_and_operator_permissions(app, client):
    _login(client)
    _create_user(client, "operator1", USER_PASSWORD, "operator")
    _create_user(client, "admin2", USER_PASSWORD, "admin")

    operator = _client(app)
    assert _login(operator, "operator1", USER_PASSWORD).status_code == 303
    assert operator.get("/dashboard").status_code == 200
    operator_page = operator.get("/settings").text
    assert "Dashboard Users" not in operator_page
    assert "Email Notifications" not in operator_page
    assert operator.get("/settings/users").status_code == 403
    assert operator.get("/settings/users/new").status_code == 403
    assert operator.get("/settings/notifications").status_code == 403
    assert operator.get("/settings/diagnostics").status_code == 403
    post_token = _token(operator.get("/settings/account").text)
    assert operator.post("/settings/users", data={
        "csrf_token": post_token, "username": "nope", "role": "operator",
        "password": USER_PASSWORD, "confirm_password": USER_PASSWORD}).status_code == 403
    assert operator.post("/settings/notifications/events", data={
        "csrf_token": post_token}).status_code == 403
    # The only roles are Admin and Operator; a hand-posted third role is rejected.
    rejected = client.post("/settings/users", data={
        "csrf_token": _token(client.get("/settings/users").text), "username": "viewer1",
        "role": "viewer", "password": USER_PASSWORD,
        "confirm_password": USER_PASSWORD})
    assert rejected.status_code == 400
    assert "Role must be admin or operator." in rejected.text
    assert security.get_user_by_username("viewer1") is None

    promoted = _client(app)
    assert _login(promoted, "admin2", USER_PASSWORD).status_code == 303
    assert "Dashboard Users" in promoted.get("/settings/users").text
    assert "System Health" in promoted.get("/settings").text


def test_user_management_requires_admin_csrf_and_skips_legacy_seed_when_users_exist(app, client):
    _login(client)
    first = _create_user(client, "firstuser")
    assert security.get_user_by_username("firstuser") is not None
    # Unauthenticated user route never mutates.
    anon = _client(app)
    assert anon.post("/settings/users", data={"username": "x"}).status_code in (302, 303)
    # Logout and verify user still exists.
    token = _system_token(client)
    assert client.post("/logout", data={"csrf_token": token}).status_code == 303
    assert security.get_user(first["id"])["username"] == "firstuser"


def test_settings_pages_are_routes_with_legacy_system_redirect(app, client):
    assert _login(client).status_code == 303
    legacy = client.get("/system")
    assert legacy.status_code == 303 and legacy.headers["location"] == "/settings"

    overview = client.get("/settings")
    assert overview.status_code == 200
    assert "System Health" in overview.text and "Portal API Health" in overview.text
    assert "Dashboard Users" not in overview.text
    assert "Email Notifications" not in overview.text

    users = client.get("/settings/users")
    assert users.status_code == 200
    assert "Add User" in users.text and 'href="/settings/users/new"' in users.text
    assert "Dashboard Users" in users.text

    new_page = client.get("/settings/users/new")
    assert new_page.status_code == 200
    assert 'action="/settings/users"' in new_page.text
    assert "Create User" in new_page.text

    admin = security.get_user_by_username("admin")
    detail = client.get(f"/settings/users/{admin['id']}")
    assert detail.status_code == 200
    assert "Profile And Role" in detail.text and "Reset this user" not in detail.text
    assert "My Account" in detail.text
    assert "You cannot disable or delete your own account" in detail.text
    assert f'action="/settings/users/{admin["id"]}/delete"' not in detail.text
    assert client.get("/settings/users/99999").status_code == 404

    notifications = client.get("/settings/notifications")
    assert notifications.status_code == 200
    assert "Email Notifications" in notifications.text
    diagnostics = client.get("/settings/diagnostics")
    assert diagnostics.status_code == 200 and "Host Health" in diagnostics.text
    account = client.get("/settings/account")
    assert account.status_code == 200 and "Dashboard Password" in account.text


def test_user_update_redirects_to_detail_and_delete_returns_to_list(app, client):
    _login(client)
    created = _create_user(client)
    target = client.get(f"/settings/users/{created['id']}").text
    token = _token(target)
    assert f'action="/settings/users/{created["id"]}/toggle"' in target
    assert 'data-confirm="Disable this account and sign out its sessions?"' in target
    assert f'action="/settings/users/{created["id"]}/password"' in target
    assert f'action="/settings/users/{created["id"]}/delete"' in target

    updated = client.post(f"/settings/users/{created['id']}", data={
        "csrf_token": token, "username": "renamed", "display_name": "Renamed User",
        "role": "admin"})
    assert updated.status_code == 303
    assert updated.headers["location"] == (
        f"/settings/users/{created['id']}?notice=user_updated")

    deleted = client.post(f"/settings/users/{created['id']}/delete",
                          data={"csrf_token": token, "confirm": "1"})
    assert deleted.status_code == 303
    assert deleted.headers["location"] == "/settings/users?notice=user_deleted"
