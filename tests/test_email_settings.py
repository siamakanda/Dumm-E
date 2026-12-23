"""Dashboard-managed email recipients, sender/subject options and test email."""
import re
import sys
import pathlib

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import admin_audit
import config
import db
import notify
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
    monkeypatch.setattr(security, "password_throttle", security.LoginThrottle())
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


def _email_config(monkeypatch, **overrides):
    values = {
        "NOTIFY_CHANNEL": "email",
        "NOTIFY_SMTP_HOST": "smtp.example.com",
        "NOTIFY_SMTP_PORT": 587,
        "NOTIFY_SMTP_SECURITY": "starttls",
        "NOTIFY_SMTP_USER": "alerts@example.com",
        "NOTIFY_SMTP_PASSWORD": "smtp-secret-pass",
        "NOTIFY_EMAIL_FROM": "Dumm-E <alerts@example.com>",
        "NOTIFY_EMAIL_TO": "env-one@example.com, env-two@example.com",
        "NOTIFY_EMAIL_SUBJECT_PREFIX": "[Dumm-E]",
    }
    values.update(overrides)
    for key, value in values.items():
        monkeypatch.setattr(config, key, value)


class _FakeSMTP:
    instances = []

    def __init__(self, host, port, timeout=None, context=None):
        self.host = host
        self.port = port
        self.messages = []
        _FakeSMTP.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def ehlo(self):
        pass

    def starttls(self, context=None):
        pass

    def login(self, user, password):
        pass

    def send_message(self, message):
        self.messages.append(message)


def _enable_fake_smtp(monkeypatch):
    _FakeSMTP.instances = []
    monkeypatch.setattr(notify.smtplib, "SMTP", _FakeSMTP)
    return _FakeSMTP


def test_system_page_shows_env_fallback_and_start_managing(client, monkeypatch):
    _email_config(monkeypatch)
    _login(client)

    html = client.get("/settings/notifications").text
    assert "Email Notifications" in html
    assert 'id="email-recipients"' in html and "Recipients" in html
    assert 'id="email-options"' in html and "Email Options" in html
    assert 'id="email-outbox-history"' in html and "Recent Notifications" in html
    assert "Using Recipients From .env" in html
    assert "env-one@example.com" in html and "env-two@example.com" in html
    assert "Start Managing Recipients" in html
    assert 'id="email-new"' not in html

    response = client.post("/settings/notifications/manage", data={"csrf_token": _token(html)})
    assert response.status_code == 303
    assert response.headers["location"] == "/settings/notifications?notice=email_imported"
    summary = notify.email_settings_summary()
    assert summary["managed"] is True
    assert [r["email"] for r in summary["recipients"]] == [
        "env-one@example.com", "env-two@example.com"]
    assert summary["active_count"] == 2
    events = [row for row in admin_audit.records()
              if row.get("event") == "email_recipients_imported"]
    assert events and events[-1]["imported"] == 2

    managed = client.get("/settings/notifications").text
    assert "Using Recipients From .env" not in managed
    assert 'id="email-new"' in managed
    assert "env-one@example.com" in managed
    assert "Reset email settings to .env" not in managed


def test_add_edit_toggle_delete_recipient_routes(client, monkeypatch):
    _email_config(monkeypatch)
    _login(client)
    notify.start_managing_email_recipients()
    page = client.get("/settings/notifications").text
    token = _token(page)

    added = client.post("/settings/notifications/recipients", data={
        "csrf_token": token, "email": "Ops@Example.com", "name": "  Operations  "})
    assert added.status_code == 303
    assert added.headers["location"] == "/settings/notifications?notice=email_recipient_added"
    row = next(r for r in notify.email_settings_summary()["recipients"]
               if r["email"] == "ops@example.com")
    assert row["name"] == "Operations" and row["active"] is True

    invalid = client.post("/settings/notifications/recipients", data={
        "csrf_token": token, "email": "not-an-email", "name": "Bad"})
    assert invalid.status_code == 400
    assert "valid email address" in invalid.text
    assert 'value="not-an-email"' in invalid.text

    duplicate = client.post("/settings/notifications/recipients", data={
        "csrf_token": token, "email": "ops@example.com"})
    assert duplicate.status_code == 400
    assert "already in the list" in duplicate.text

    edited = client.post(f"/settings/notifications/recipients/{row['id']}", data={
        "csrf_token": token, "email": "oncall@example.com", "name": "On-call"})
    assert edited.status_code == 303
    assert edited.headers["location"] == "/settings/notifications?notice=email_recipient_updated"
    updated = next(r for r in notify.email_settings_summary()["recipients"]
                   if r["id"] == row["id"])
    assert updated["email"] == "oncall@example.com" and updated["name"] == "On-call"

    disabled = client.post(f"/settings/notifications/recipients/{row['id']}/toggle",
                           data={"csrf_token": token})
    assert disabled.headers["location"] == "/settings/notifications?notice=email_recipient_disabled"
    assert next(r for r in notify.email_settings_summary()["recipients"]
                if r["id"] == row["id"])["active"] is False
    enabled = client.post(f"/settings/notifications/recipients/{row['id']}/toggle",
                          data={"csrf_token": token})
    assert enabled.headers["location"] == "/settings/notifications?notice=email_recipient_enabled"

    unconfirmed = client.post(f"/settings/notifications/recipients/{row['id']}/delete",
                              data={"csrf_token": token})
    assert unconfirmed.status_code == 400
    assert "Confirm recipient deletion" in unconfirmed.text
    assert any(r["id"] == row["id"] for r in notify.email_settings_summary()["recipients"])

    deleted = client.post(f"/settings/notifications/recipients/{row['id']}/delete",
                          data={"csrf_token": token, "confirm": "1"})
    assert deleted.status_code == 303
    assert all(r["id"] != row["id"] for r in
               notify.email_settings_summary()["recipients"])
    actions = [event.get("event") for event in admin_audit.records()]
    for expected in ("email_recipient_added", "email_recipient_updated",
                     "email_recipient_toggled", "email_recipient_deleted"):
        assert expected in actions

    missing = client.post("/settings/notifications/recipients/9999/toggle",
                          data={"csrf_token": token})
    assert missing.status_code == 404


def test_recipient_routes_require_auth_and_csrf(client):
    assert client.post("/settings/notifications/manage").status_code == 303
    _login(client)
    assert client.post("/settings/notifications/recipients", data={"email": "a@b.com"}).status_code == 403
    assert client.post("/settings/notifications/test").status_code == 403
    assert client.post("/settings/notifications/options", data={"email_from": "x@y.com"}).status_code == 403


def test_managed_delivery_uses_active_recipients_and_never_falls_back(client, monkeypatch):
    _email_config(monkeypatch)
    smtp_cls = _enable_fake_smtp(monkeypatch)
    _login(client)
    notify.start_managing_email_recipients()
    token = _token(client.get("/settings/notifications").text)
    client.post("/settings/notifications/recipients", data={
        "csrf_token": token, "email": "third@example.com", "name": "Third"})
    rows = notify.email_settings_summary()["recipients"]
    second = next(r for r in rows if r["email"] == "env-two@example.com")

    result = notify.send("test_email", "hello")
    assert result["sent"] is True
    message = smtp_cls.instances[-1].messages[-1]
    to_header = message["To"]
    assert "third@example.com" in to_header and "env-one@example.com" in to_header
    assert "env-two@example.com" in to_header

    client.post(f"/settings/notifications/recipients/{second['id']}/toggle",
                data={"csrf_token": token})
    assert notify.send("test_email", "again")["sent"] is True
    to_header = smtp_cls.instances[-1].messages[-1]["To"]
    assert "env-two@example.com" not in to_header
    assert "env-one@example.com" in to_header

    for row in notify.email_settings_summary()["recipients"]:
        client.post(f"/settings/notifications/recipients/{row['id']}/delete",
                    data={"csrf_token": token, "confirm": "1"})
    failed = notify.send("test_email", "none left")
    assert failed["sent"] is False
    assert "No active email recipients configured" in failed["error"]


def test_start_managing_reports_invalid_env_snippet(monkeypatch):
    _email_config(monkeypatch, NOTIFY_EMAIL_TO="not-an-email")
    with pytest.raises(ValueError, match="invalid recipient"):
        notify.start_managing_email_recipients()
    assert notify.email_settings_summary()["managed"] is False


def test_sender_and_subject_overrides(client, monkeypatch):
    _email_config(monkeypatch)
    smtp_cls = _enable_fake_smtp(monkeypatch)
    _login(client)
    notify.start_managing_email_recipients()
    token = _token(client.get("/settings/notifications").text)

    saved = client.post("/settings/notifications/options", data={
        "csrf_token": token,
        "email_from": "Dumm-E Alerts <alerts2@example.com>",
        "email_subject_prefix": "[Rates]",
    })
    assert saved.status_code == 303
    assert saved.headers["location"] == "/settings/notifications?notice=email_options_saved"
    summary = notify.email_settings_summary()
    assert summary["effective_from"] == "Dumm-E Alerts <alerts2@example.com>"
    assert summary["effective_subject_prefix"] == "[Rates]"
    page = client.get("/settings/notifications").text
    assert "alerts2@example.com" in page and "[Rates]" in page

    invalid = client.post("/settings/notifications/options", data={
        "csrf_token": token, "email_from": "bad-from", "email_subject_prefix": "x" * 41})
    assert invalid.status_code == 400
    assert "From address" in invalid.text or "Subject prefix" in invalid.text

    multiple = client.post("/settings/notifications/options", data={
        "csrf_token": token, "email_from": "a@example.com, b@example.com",
        "email_subject_prefix": "[X]"})
    assert multiple.status_code == 400
    assert "single address" in multiple.text

    assert notify.send("test_email", "override check")["sent"] is True
    message = smtp_cls.instances[-1].messages[-1]
    assert message["From"] == "Dumm-E Alerts <alerts2@example.com>"
    assert message["Subject"].startswith("[Rates] test email:")

    cleared = client.post("/settings/notifications/options", data={
        "csrf_token": token, "email_from": "", "email_subject_prefix": ""})
    assert cleared.status_code == 303
    summary = notify.email_settings_summary()
    assert summary["managed"] is True
    assert summary["from_override"] == "" and summary["subject_prefix_override"] == ""
    assert summary["effective_from"] == "Dumm-E <alerts@example.com>"
    assert summary["effective_subject_prefix"] == "[Dumm-E]"
    assert "Reset email settings to .env" not in client.get("/settings/notifications").text


def test_test_email_button_and_guards(client, monkeypatch):
    _email_config(monkeypatch)
    smtp_cls = _enable_fake_smtp(monkeypatch)
    _login(client)
    notify.start_managing_email_recipients()
    token = _token(client.get("/settings/notifications").text)

    sent = client.post("/settings/notifications/test", data={"csrf_token": token})
    assert sent.status_code == 303
    assert sent.headers["location"] == "/settings/notifications?notice=email_test_sent"
    # The web request queues the test email without blocking on SMTP.
    assert smtp_cls.instances == []
    assert notify.queue_summary()["pending"] == 1
    delivered = notify.deliver_pending()
    assert delivered and delivered[0]["sent"] is True
    message = smtp_cls.instances[-1].messages[-1]
    assert "test notification from dumm-e" in message.get_content().lower()
    assert "env-one@example.com" in message["To"]
    assert "Requested by:" in message.get_content() or "requested_by" in message.get_content()

    throttled = client.post("/settings/notifications/test", data={"csrf_token": token})
    assert throttled.status_code == 429
    assert "Wait a moment" in throttled.text

    conn = db.connect()
    try:
        with conn:
            conn.execute("DELETE FROM settings WHERE key='notify_test_last_at'")
    finally:
        conn.close()
    monkeypatch.setattr(config, "NOTIFY_CHANNEL", "none")
    disabled = client.post("/settings/notifications/test", data={"csrf_token": token})
    assert disabled.status_code == 400
    assert "NOTIFY_CHANNEL=email" in disabled.text


def test_switch_api_endpoint_failure_sends_email_to_active_recipients(monkeypatch):
    from portal import PortalContractError
    import portal_health

    _email_config(monkeypatch)
    smtp_cls = _enable_fake_smtp(monkeypatch)
    notify.start_managing_email_recipients()

    class BrokenSwitch:
        def list_carriers(self):
            return [{"id": 59, "name": "BTCL Carrier"}]

        def list_decks(self):
            return []

        def list_trunks(self):
            raise PortalContractError(
                "GET carrier-trunks failed (404): not found", action="GET carrier-trunks",
                method="GET", path="carrier-trunks", status=404, kind="endpoint_moved")

    evaluation = portal_health.run_probe(BrokenSwitch(), now="2026-12-23T10:00:00Z")

    assert evaluation["status"] == portal_health.BROKEN
    assert evaluation["notified"] == "portal_api_broken"
    message = smtp_cls.instances[-1].messages[-1]
    assert message["To"] == "env-one@example.com, env-two@example.com"
    assert message["Subject"].startswith("[Dumm-E] portal api broken:")
    body = message.get_content()
    assert "Portal API broken" in body
    assert "carrier-trunks" in body and "404" in body
    assert "GET" in body and "endpoint moved" in body
    assert "env-one@example.com" not in body  # recipients stay in headers, not body


def test_health_alert_uses_dashboard_managed_recipients(monkeypatch):
    from portal import PortalContractError
    import portal_health

    _email_config(monkeypatch, NOTIFY_EMAIL_TO="legacy@example.com")
    smtp_cls = _enable_fake_smtp(monkeypatch)
    notify.start_managing_email_recipients()
    records = notify.email_settings_summary()["recipients"]
    notify.update_email_recipient(records[0]["id"], "ops@example.com", "Ops")
    notify.add_email_recipient("oncall@example.com", "On-call")

    class BrokenSwitch:
        def list_carriers(self):
            return [{"id": 59, "name": "BTCL Carrier"}]

        def list_decks(self):
            return []

        def list_trunks(self):
            raise PortalContractError(
                "GET carrier-trunks failed (503): down", action="GET carrier-trunks",
                method="GET", path="carrier-trunks", status=503, kind="server_error")

    first = portal_health.run_probe(BrokenSwitch(), now="2026-12-23T10:00:00Z")
    assert first["status"] == portal_health.DEGRADED
    assert smtp_cls.instances == []  # transient first failure is below threshold

    second = portal_health.run_probe(BrokenSwitch(), now="2026-12-23T10:10:00Z")
    assert second["status"] == portal_health.BROKEN
    assert second["notified"] == "portal_api_broken"
    message = smtp_cls.instances[-1].messages[-1]
    to_header = message["To"]
    assert "Ops <ops@example.com>" in to_header and "On-call <oncall@example.com>" in to_header
    assert "legacy@example.com" not in to_header


def test_email_event_preferences_filter_only_email_events(client, monkeypatch):
    _email_config(monkeypatch)
    smtp_cls = _enable_fake_smtp(monkeypatch)
    _login(client)
    notify.start_managing_email_recipients()
    token = _token(client.get("/settings/notifications").text)

    saved = client.post("/settings/notifications/events", data={
        "csrf_token": token, "failures": "1", "portal": "1"})
    assert saved.status_code == 303
    assert saved.headers["location"] == "/settings/notifications?notice=email_events_saved"
    prefs = notify.email_event_preferences()
    assert prefs == {"activation": False, "failures": True, "portal": True}
    page = client.get("/settings/notifications").text
    assert "Email Events" in page and "Deck activated" in page

    activated = notify.send("deck_activated", "Deck is live")
    assert activated["filtered"] is True and activated["skipped"] is True
    assert smtp_cls.instances == [] and notify.queue_summary()["pending"] == 0

    assert notify.send("job_failed", "failure")["sent"] is True
    assert len(smtp_cls.instances) == 1
    assert notify.send("portal_api_broken", "portal")["sent"] is True
    assert notify.send("test_email", "test")["sent"] is True
    assert len(smtp_cls.instances) == 3

    # Enabling activation again lets the next activation email through.
    assert client.post("/settings/notifications/events", data={
        "csrf_token": token, "activation": "1", "failures": "1", "portal": "1"
    }).status_code == 303
    assert notify.send("deck_activated", "Deck is live again")["sent"] is True
    assert "deck activated" in smtp_cls.instances[-1].messages[-1]["Subject"].lower()


def test_outbox_history_and_retry_failed_notifications(client, monkeypatch):
    _email_config(monkeypatch)
    smtp_cls = _enable_fake_smtp(monkeypatch)
    _login(client)
    notify.start_managing_email_recipients()
    token = _token(client.get("/settings/notifications").text)

    class FailingSMTP:
        def __init__(self, *args, **kwargs):
            raise OSError("smtp down")

    monkeypatch.setattr(notify.smtplib, "SMTP", FailingSMTP)
    failed = notify.send("job_failed", "first failure", job_id=7)
    assert failed["sent"] is False and failed["queued"] is True
    # Exhaust retries quickly: force the row to failed.
    conn = db.connect()
    try:
        with conn:
            conn.execute(
                "UPDATE notifications SET status='failed', attempts=6,"
                " last_error='smtp down', updated_at='2026-12-23T00:00:00Z'"
                " WHERE id=?", (failed["notification_id"],))
    finally:
        conn.close()
    summary = notify.queue_summary()
    assert summary["failed"] == 1 and summary["last_error"] == "smtp down"

    page = client.get("/settings/notifications").text
    assert "Recent Notifications" in page and "first failure" in page
    assert "smtp down" in page and "Retry All Failed" in page

    # Restore working SMTP and retry through the dashboard route.
    smtp_cls = _enable_fake_smtp(monkeypatch)
    retried = client.post("/settings/notifications/retry-failed", data={
        "csrf_token": token, "notification_id": str(failed["notification_id"])})
    assert retried.status_code == 303
    assert retried.headers["location"] == "/settings/notifications?notice=email_failed_retried"
    assert notify.queue_summary()["failed"] == 0
    assert notify.queue_summary()["pending"] == 1
    delivered = notify.deliver_pending()
    assert delivered and delivered[0]["sent"] is True
    message = smtp_cls.instances[-1].messages[-1]
    assert message["Subject"].startswith("[Dumm-E] job failed:")

    # No failed rows left -> notice instead of a spurious retry.
    none_left = client.post("/settings/notifications/retry-failed", data={"csrf_token": token})
    assert none_left.headers["location"] == "/settings/notifications?notice=email_no_failed"
    actions = [row.get("event") for row in admin_audit.records()]
    assert "email_notifications_retried" in actions
