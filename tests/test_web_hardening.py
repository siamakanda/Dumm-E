"""Web/security structured logging, request-id correlation and admin audit trail."""
import json
import pathlib
import re
import sys



import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import admin_audit
import config
import db
import jobs
import learning
from webapp import security
from webapp.app import create_app

PASSWORD_HASH = security.hash_password("s3cret")
TOKEN_RE = re.compile(r'name="csrf_token" value="([^"]+)"')
REQUEST_ID_RE = re.compile(r'Request ID:\s*<span class="mono">([0-9a-f]+)</span>')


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
    assert match, "no csrf_token in page"
    return match.group(1)


def _login(client, *, headers=None) -> None:
    page = client.get("/login")
    response = client.post("/login", data={
        "username": "admin", "password": "s3cret", "csrf_token": _token(page.text)},
        headers=headers or {})
    assert response.status_code == 303


def _web_records() -> list[dict]:
    path = pathlib.Path(config.WEB_LOG)
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


def _events(name: str) -> list[dict]:
    return [item for item in _web_records() if item.get("event") == name]


# --- login / logout security events -----------------------------------------

def test_login_failure_success_throttle_and_logout_are_logged_without_secrets(client):
    page = client.get("/login")
    token = _token(page.text)
    failed = client.post("/login", data={
        "username": "admin", "password": "wrong-password", "csrf_token": token},
        headers={"X-Real-IP": "203.0.113.10"})
    assert failed.status_code == 401
    failure = _events("login_failure")[-1]
    assert failure["level"] == "warn" and failure["status"] == 401
    assert failure["ip"] == "203.0.113.10" and failure["path"] == "/login"
    assert failure["attempted_user"] == "admin"
    assert "request_id" in failure and failure["request_id"]

    good = client.post("/login", data={
        "username": "admin", "password": "s3cret", "csrf_token": token},
        headers={"X-Real-IP": "203.0.113.11"})
    assert good.status_code == 303
    success = _events("login_success")[-1]
    assert success["actor"] == "admin" and success["status"] == 303
    assert success["ip"] == "203.0.113.11"

    token = _token(client.get("/login").text)     # login rotates the CSRF token
    for _ in range(5):
        assert client.post("/login", data={
            "username": "admin", "password": "nope", "csrf_token": token},
            headers={"X-Real-IP": "203.0.113.12"}).status_code == 401
    throttled = client.post("/login", data={
        "username": "admin", "password": "nope", "csrf_token": token},
        headers={"X-Real-IP": "203.0.113.12"})
    assert throttled.status_code == 429
    event = _events("login_throttled")[-1]
    assert event["status"] == 429 and event["ip"] == "203.0.113.12"
    assert event["attempted_user"] == "admin"

    authed = client.get("/dashboard")
    logout = client.post("/logout", data={"csrf_token": _token(authed.text)})
    assert logout.status_code == 303
    out = _events("logout")[-1]
    assert out["actor"] == "admin" and out["status"] == 303

    raw = pathlib.Path(config.WEB_LOG).read_text(encoding="utf-8")
    assert "wrong-password" not in raw and "nope" not in raw and "s3cret" not in raw


def test_mutation_request_is_logged_with_actor_status_latency_and_request_id(client):
    _login(client)
    page = client.get("/dashboard")
    response = client.post("/logout", data={"csrf_token": _token(page.text)})

    assert response.status_code == 303
    assert re.fullmatch(r"[0-9a-f]{8}", response.headers["X-Request-ID"])
    mutations = [item for item in _events("mutation")
                 if item.get("path") == "/logout" and item.get("method") == "POST"]
    assert mutations
    record = mutations[-1]
    assert record["status"] == 303
    assert record["actor"] == "admin"
    assert record["request_id"] == response.headers["X-Request-ID"]
    assert isinstance(record["latency_ms"], (int, float)) and record["latency_ms"] >= 0
    assert record["method"] == "POST" and record["path"] == "/logout"


# --- CSRF, HTTP errors and 500s ---------------------------------------------

def test_csrf_rejection_logs_event_and_shares_request_id_with_error_page(client):
    _login(client)
    client.get("/login")
    response = client.post(
        "/logout", headers={"X-Real-IP": "203.0.113.20"})

    assert response.status_code == 403
    request_id = response.headers["X-Request-ID"]
    match = REQUEST_ID_RE.search(response.text)
    assert match and match.group(1) == request_id
    rejected = [item for item in _events("csrf_rejected")
                if item.get("request_id") == request_id]
    assert len(rejected) == 1
    assert rejected[0]["level"] == "warn" and rejected[0]["status"] == 403
    assert rejected[0]["actor"] == "admin"
    assert rejected[0]["ip"] == "203.0.113.20"
    assert rejected[0]["method"] == "POST" and rejected[0]["path"] == "/logout"
    assert any(item.get("request_id") == request_id and item.get("event") == "request_error"
               and item.get("status") == 403 for item in _web_records())


def test_unknown_page_error_carries_request_id_in_header_and_log(client):
    _login(client)
    response = client.get("/does-not-exist")

    assert response.status_code == 404
    request_id = response.headers["X-Request-ID"]
    assert request_id and request_id in response.text
    record = [item for item in _events("request_error")
              if item.get("request_id") == request_id][-1]
    assert record["status"] == 404 and record["path"] == "/does-not-exist"
    assert record["actor"] == "admin" and record["level"] == "warn"


def test_unhandled_server_error_logs_redacted_traceback_with_request_id(
        app, monkeypatch):
    monkeypatch.setattr(config, "PASSWORD", "top-secret-portal-password")

    @app.get("/boom")
    def boom():
        raise RuntimeError("boom top-secret-portal-password")

    raw = TestClient(app, follow_redirects=False, raise_server_exceptions=False)
    _login(raw)
    response = raw.get("/boom")

    assert response.status_code == 500
    request_id = response.headers["X-Request-ID"]
    match = REQUEST_ID_RE.search(response.text)
    assert match and match.group(1) == request_id
    errors = [item for item in _events("server_error")
              if item.get("request_id") == request_id]
    assert len(errors) == 1
    error = errors[0]
    assert error["level"] == "error" and error["status"] == 500
    assert error["path"] == "/boom" and error["actor"] == "admin"
    assert "RuntimeError" in error["traceback"]
    assert "top-secret-portal-password" not in error["error"]
    assert "top-secret-portal-password" not in error["traceback"]
    assert "***" in error["traceback"]
    raw_log = pathlib.Path(config.WEB_LOG).read_text(encoding="utf-8")
    assert "top-secret-portal-password" not in raw_log


# --- append-only admin audit ------------------------------------------------

def _seed_trunk():
    conn = db.connect()
    try:
        with conn:
            conn.execute(
                "INSERT OR IGNORE INTO carriers(id, switch_carrier_id, name)"
                " VALUES (1, '59', 'BTCL Test Carrier')")
            conn.execute(
                "INSERT OR REPLACE INTO trunks"
                " (id, carrier_id, name, active_deck_id, synced_at)"
                " VALUES (87, 1, 'BTCL TNT TRUNK', 203, '2026-12-15T10:00:00Z')")
    finally:
        conn.close()


def test_audit_admin_view_filters_and_csv_export(client):
    admin_audit.emit("task_deleted", actor="admin", target_type="job", target_id=5,
                     job_id=5, details={"why": "cleanup"})
    admin_audit.emit("learning_profile_toggled", actor="bob",
                     target_type="header_profile", target_id=9, active=True)
    _login(client)

    page = client.get("/audit?view=admin")
    assert page.status_code == 200
    assert "Admin audit" in page.text
    assert "task_deleted" in page.text and "learning_profile_toggled" in page.text
    assert "Export CSV" in page.text and "/audit/admin.csv" in page.text

    filtered = client.get("/audit?view=admin&actor=bob").text
    assert "learning_profile_toggled" in filtered and "task_deleted" not in filtered
    by_event = client.get("/audit?view=admin&event=task_deleted").text
    assert "task_deleted" in by_event and "learning_profile_toggled" not in by_event
    by_job = client.get("/audit?view=admin&job=5").text
    assert "task_deleted" in by_job
    by_q = client.get("/audit?view=admin&q=cleanup").text
    assert "task_deleted" in by_q
    bad = client.get("/audit?view=admin&date_from=nope")
    assert "valid date" in bad.text

    exported = client.get("/audit/admin.csv?view=admin&actor=admin")
    assert exported.status_code == 200
    assert "text/csv" in exported.headers["content-type"]
    assert "attachment" in exported.headers["content-disposition"]
    assert "task_deleted" in exported.text and "learning_profile_toggled" not in exported.text
    assert exported.text.splitlines()[0].startswith("ts,event,actor,target_type")


def test_system_page_shows_recent_security_events(client):
    _login(client)

    page = client.get("/settings/diagnostics")

    assert page.status_code == 200
    assert "Recent security events" in page.text
    assert "login_success" in page.text and "admin" in page.text
    assert 'href="/audit?view=security"' in page.text
    assert 'href="/audit?view=admin"' in page.text


def test_audit_security_view_filters_and_csv_export(client):
    import web_log

    web_log.emit("custom_security_event", level="warn", actor="bob",
                 ip="203.0.113.9", path="/x", status=418, message="teapot")
    _login(client)

    page = client.get("/audit?view=security")
    assert page.status_code == 200
    assert "Security events" in page.text and "login_success" in page.text
    assert "Export CSV" in page.text and "/audit/security.csv" in page.text

    filtered = client.get("/audit?view=security&event=custom_security_event").text
    assert "custom_security_event" in filtered and "login_success" not in filtered
    by_actor = client.get("/audit?view=security&actor=bob").text
    assert "custom_security_event" in by_actor and "login_success" not in by_actor
    by_q = client.get("/audit?view=security&q=teapot").text
    assert "custom_security_event" in by_q
    bad = client.get("/audit?view=security&date_from=nope")
    assert "valid date" in bad.text

    exported = client.get("/audit/security.csv?view=security&event=custom_security_event")
    assert exported.status_code == 200
    assert "text/csv" in exported.headers["content-type"]
    assert "attachment" in exported.headers["content-disposition"]
    assert exported.text.splitlines()[0].startswith("ts,level,event,actor,ip")
    assert "custom_security_event" in exported.text and "login_success" not in exported.text


def test_task_deletion_and_learning_changes_are_written_to_admin_audit(client):
    _seed_trunk()
    _login(client)
    job_id = jobs.create_job(status="draft", trunk_id=87)
    job_page = client.get(f"/jobs/{job_id}/understood").text
    deleted = client.post(f"/jobs/{job_id}/discard", data={
        "csrf_token": _token(job_page), "confirm_discard": "1"})
    assert deleted.status_code == 303
    assert jobs.get_job(job_id) is None
    records = admin_audit.records()
    deletion = [r for r in records if r["event"] == "task_deleted"][-1]
    assert deletion["actor"] == "admin" and deletion["target_id"] == job_id
    assert deletion["job_id"] == job_id and deletion["from_status"] == "draft"

    profile_id = learning.save_profile(
        carrier_id=1, headers=["ColA", "ColB", "ColC"],
        column_map={"prefix": "ColA", "inter_rate": "ColB", "intra_rate": "ColC"},
        confirmed_by="admin")
    global_ids = learning.save_global_aliases(
        {"prefix": "ColA"}, confirmed_by="admin", source_carrier_id=1)
    learning_page = client.get("/learning").text
    token = _token(learning_page)
    assert client.post(f"/learning/profile/{profile_id}/toggle",
                       data={"csrf_token": token}).status_code == 303
    assert client.post(f"/learning/profile/{profile_id}/keep",
                       data={"csrf_token": token}).status_code == 303
    assert client.post(f"/learning/global-alias/{global_ids[0]}/toggle",
                       data={"csrf_token": token}).status_code == 303
    assert client.post(f"/learning/global-alias/{global_ids[0]}/keep",
                       data={"csrf_token": token}).status_code == 303
    assert client.post("/learning/aliases", data={
        "csrf_token": token, "alias": "My Alias", "trunk_id": "87",
        "carrier_id": "1", "sender_domain": ""}).status_code == 303

    events = [r["event"] for r in admin_audit.records()]
    assert "task_deleted" in events
    assert "learning_profile_toggled" in events
    assert "learning_profile_kept" in events
    assert "learning_global_alias_toggled" in events
    assert "learning_global_alias_kept" in events
    assert "learning_alias_created" in events
