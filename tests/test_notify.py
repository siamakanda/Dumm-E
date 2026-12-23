"""D8/M10: failure/rollback notification channels and best-effort hooks."""
import pathlib
import sys
import threading
import time

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import assignments
import config
import daemon
import job_publisher
import jobs
import notify
import worker


class FakeResponse:
    def __init__(self, status_code=200, error=None):
        self.status_code = status_code
        self.error = error

    def raise_for_status(self):
        if self.error:
            raise self.error


def _capture_post(monkeypatch, response=None):
    calls = []

    def fake_post(url, json=None, timeout=None):
        calls.append((url, json, timeout))
        return response or FakeResponse()

    monkeypatch.setattr(notify.requests, "post", fake_post)
    return calls


def test_none_channel_is_a_noop(monkeypatch):
    calls = _capture_post(monkeypatch)

    result = notify.send("job_failed", "boom", job_id=1)

    assert result == {"sent": False, "channel": "none", "skipped": True}
    assert calls == []


@pytest.mark.parametrize("channel", ["webhook", "slack", "discord"])
def test_webhook_channels_post_the_right_payload(monkeypatch, channel):
    monkeypatch.setattr(config, "NOTIFY_CHANNEL", channel)
    monkeypatch.setattr(config, "NOTIFY_WEBHOOK_URL", "https://hook.example/x")
    calls = _capture_post(monkeypatch)

    result = notify.send("job_failed", "Job #7 failed", job_id=7,
                         details={"reason": "bad upload"})

    assert result == {"sent": True, "channel": channel, "status_code": 200}
    url, payload, timeout = calls[0]
    assert url == "https://hook.example/x"
    assert timeout == config.NOTIFY_TIMEOUT_SECONDS
    if channel == "slack":
        assert payload == {"text": "[Dumm-E] Job #7 failed"}
    elif channel == "discord":
        assert payload == {"content": "[Dumm-E] Job #7 failed"}
    else:
        assert payload["text"] == "[Dumm-E] Job #7 failed"
        assert payload["event"] == "job_failed"
        assert payload["job_id"] == 7
        assert payload["details"] == {"reason": "bad upload"}


def test_telegram_uses_token_url_and_redacts_it_from_errors(monkeypatch):
    monkeypatch.setattr(config, "NOTIFY_CHANNEL", "telegram")
    monkeypatch.setattr(config, "NOTIFY_TELEGRAM_TOKEN", "secret-token")
    monkeypatch.setattr(config, "NOTIFY_TELEGRAM_CHAT_ID", "4242")
    calls = _capture_post(monkeypatch)

    ok = notify.send("rollback", "Rollback complete")

    assert ok["sent"] is True
    url, payload, _ = calls[0]
    assert url.endswith("/botsecret-token/sendMessage")
    assert payload == {"chat_id": "4242", "text": "[Dumm-E] Rollback complete"}

    def failing_post(url, json=None, timeout=None):
        raise RuntimeError(f"post failed for {url}")

    monkeypatch.setattr(notify.requests, "post", failing_post)
    failed = notify.send("rollback", "Rollback complete")

    assert failed["sent"] is False
    assert "secret-token" not in failed["error"]
    assert "***" in failed["error"]


def test_missing_configuration_and_unknown_channel_never_raise(monkeypatch):
    monkeypatch.setattr(config, "NOTIFY_CHANNEL", "webhook")
    monkeypatch.setattr(config, "NOTIFY_WEBHOOK_URL", "")
    missing = notify.send("x", "y")
    assert missing["sent"] is False and "NOTIFY_WEBHOOK_URL" in missing["error"]

    monkeypatch.setattr(config, "NOTIFY_CHANNEL", "telegram")
    monkeypatch.setattr(config, "NOTIFY_TELEGRAM_TOKEN", "")
    assert notify.send("x", "y")["sent"] is False

    monkeypatch.setattr(config, "NOTIFY_CHANNEL", "pigeon")
    unknown = notify.send("x", "y")
    assert unknown["sent"] is False and "unknown NOTIFY_CHANNEL" in unknown["error"]

    monkeypatch.setattr(config, "NOTIFY_CHANNEL", "webhook")
    monkeypatch.setattr(config, "NOTIFY_WEBHOOK_URL", "https://hook.example/x")
    _capture_post(monkeypatch, FakeResponse(500, RuntimeError("HTTP 500")))
    failed = notify.send("x", "y")
    assert failed["sent"] is False and "HTTP 500" in failed["error"]


class _Portal:
    def __init__(self, current=199):
        self.trunk = {"id": 87, "rate_deck_id": current}
        self.assigned = []

    def get_trunk(self, trunk_id):
        return dict(self.trunk)

    def assign_rate_deck(self, trunk_id, deck_id):
        self.assigned.append((trunk_id, deck_id))
        self.trunk["rate_deck_id"] = deck_id
        return {"id": trunk_id, "rate_deck_id": deck_id}


def test_rollback_job_notifies_success_and_refusal(monkeypatch):
    calls = []
    monkeypatch.setattr(
        notify, "send",
        lambda event, message, **kw: calls.append((event, message, kw)) or {"sent": True})

    job_id = assignments.schedule(deck_id=199, deck_name="D", trunk_id=87,
                                  trunk_name="BTCL TNT TRUNK",
                                  run_at="2026-12-01T00:00:00Z")
    conn = assignments.connect()
    try:
        assignments.set_previous_deck(job_id, 150, conn=conn)
        assignments.claim(job_id, "2026-12-01T00:00:00Z", conn=conn)
        assignments.finish(job_id, assignments.DONE, conn=conn)
    finally:
        conn.close()

    worker.rollback_job(_Portal(), job_id)
    assert calls[-1][0] == "rollback"
    assert "restored to deck #150" in calls[-1][1]

    worker.rollback_job(_Portal(), 99999)
    assert calls[-1][0] == "rollback_failed"
    assert "not found" in calls[-1][1]


def test_publish_failure_notifies_job_failed(monkeypatch):
    calls = []
    monkeypatch.setattr(
        notify, "send",
        lambda event, message, **kw: calls.append((event, message, kw)) or {"sent": True})
    job_id = jobs.create_job(status="approved")
    conn = jobs.db.connect()
    try:
        result = job_publisher._fail(job_id, "switch rejected the upload", conn)
    finally:
        conn.close()

    assert result == "failed"
    assert calls[-1][0] == "job_failed"
    assert calls[-1][2]["job_id"] == job_id
    assert "switch rejected the upload" in calls[-1][1]


# --------------------------------------------------------------------------- #
# SMTP email channel                                                          #
# --------------------------------------------------------------------------- #

def _fake_smtp():
    class FakeSMTP:
        instances = []

        def __init__(self, host, port, timeout=None, context=None):
            self.host = host
            self.port = port
            self.timeout = timeout
            self.context = context
            self.calls = []
            self.message = None
            FakeSMTP.instances.append(self)

        def __enter__(self):
            self.calls.append("enter")
            return self

        def __exit__(self, *_exc):
            self.calls.append("exit")
            return False

        def ehlo(self):
            self.calls.append("ehlo")

        def starttls(self, context=None):
            self.calls.append(("starttls", context))

        def login(self, user, password):
            self.calls.append(("login", user, password))

        def send_message(self, message):
            self.message = message
            self.calls.append(("send", message))

    return FakeSMTP


def _email_config(monkeypatch, **overrides):
    values = {
        "NOTIFY_CHANNEL": "email",
        "NOTIFY_SMTP_HOST": "smtp.example.com",
        "NOTIFY_SMTP_PORT": 587,
        "NOTIFY_SMTP_SECURITY": "starttls",
        "NOTIFY_SMTP_USER": "alerts@example.com",
        "NOTIFY_SMTP_PASSWORD": "smtp-secret-pass",
        "NOTIFY_EMAIL_FROM": "Dumm-E <alerts@example.com>",
        "NOTIFY_EMAIL_TO": "ops@example.com, oncall@example.com",
        "NOTIFY_EMAIL_SUBJECT_PREFIX": "[Dumm-E]",
        "NOTIFY_TIMEOUT_SECONDS": 10,
    }
    values.update(overrides)
    for key, value in values.items():
        monkeypatch.setattr(config, key, value)


def test_email_channel_sends_via_starttls_with_multiple_recipients(monkeypatch):
    _email_config(monkeypatch, NOTIFY_EMAIL_TO="ops@example.com; oncall@example.com")
    FakeSMTP = _fake_smtp()
    monkeypatch.setattr(notify.smtplib, "SMTP", FakeSMTP)

    result = notify.send("job_failed", "Job #7 failed", job_id=7,
                         details={"reason": "bad upload"})

    assert result == {"sent": True, "channel": "email", "recipients": 2}
    smtp = FakeSMTP.instances[0]
    assert (smtp.host, smtp.port, smtp.timeout) == (
        "smtp.example.com", 587, config.NOTIFY_TIMEOUT_SECONDS)
    assert smtp.calls.count("ehlo") == 2
    assert any(call[0] == "starttls" for call in smtp.calls if isinstance(call, tuple))
    assert ("login", "alerts@example.com", "smtp-secret-pass") in smtp.calls
    message = smtp.message
    assert message["From"] == "Dumm-E <alerts@example.com>"
    assert message["To"] == "ops@example.com, oncall@example.com"
    assert message["Subject"].startswith("[Dumm-E] job failed:")
    assert "Job #7 failed" in message["Subject"]
    body = message.get_content()
    assert "Job #7 failed" in body
    assert "event:".lower() in body.lower() and "Job failed" in body
    assert "Level:" in body and "Error" in body
    assert "Task:" in body and "#7" in body
    assert "Details" in body and "Reason:" in body and "bad upload" in body


def test_email_channel_supports_ssl_and_skips_optional_login(monkeypatch):
    _email_config(monkeypatch, NOTIFY_SMTP_SECURITY="ssl", NOTIFY_SMTP_PORT=465,
                  NOTIFY_SMTP_USER="", NOTIFY_SMTP_PASSWORD="",
                  NOTIFY_EMAIL_FROM="dumm-e@example.com",
                  NOTIFY_EMAIL_TO="ops@example.com")
    FakeSMTP = _fake_smtp()
    FakeSSL = _fake_smtp()
    monkeypatch.setattr(notify.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(notify.smtplib, "SMTP_SSL", FakeSSL)

    result = notify.send("rollback", "Rollback complete")

    assert result == {"sent": True, "channel": "email", "recipients": 1}
    assert FakeSMTP.instances == []
    smtp = FakeSSL.instances[0]
    assert smtp.port == 465 and smtp.context is not None
    assert not any(call[0] == "starttls" for call in smtp.calls
                   if isinstance(call, tuple))
    assert not any(call[0] == "login" for call in smtp.calls
                   if isinstance(call, tuple))
    assert smtp.message["From"] == "dumm-e@example.com"


def test_email_channel_plain_relay_and_validation_errors(monkeypatch):
    _email_config(monkeypatch, NOTIFY_SMTP_SECURITY="none", NOTIFY_SMTP_PORT=25,
                  NOTIFY_SMTP_USER="", NOTIFY_SMTP_PASSWORD="",
                  NOTIFY_EMAIL_FROM="dumm-e@example.com")
    FakeSMTP = _fake_smtp()
    monkeypatch.setattr(notify.smtplib, "SMTP", FakeSMTP)

    result = notify.send("portal_api_broken", "Portal API broken")

    assert result["sent"] is True
    smtp = FakeSMTP.instances[0]
    assert smtp.port == 25
    assert not any(call[0] == "starttls" for call in smtp.calls
                   if isinstance(call, tuple))

    cases = [
        ({"NOTIFY_SMTP_HOST": ""}, "NOTIFY_SMTP_HOST"),
        ({"NOTIFY_EMAIL_TO": ""}, "NOTIFY_EMAIL_TO"),
        ({"NOTIFY_EMAIL_FROM": "", "NOTIFY_SMTP_USER": ""}, "NOTIFY_EMAIL_FROM"),
        ({"NOTIFY_SMTP_USER": "alerts@example.com", "NOTIFY_SMTP_PASSWORD": ""},
         "NOTIFY_SMTP_PASSWORD"),
        ({"NOTIFY_SMTP_SECURITY": "bogus"}, "NOTIFY_SMTP_SECURITY"),
    ]
    for overrides, expected in cases:
        _email_config(monkeypatch, **overrides)
        failed = notify.send("x", "y")
        assert failed["sent"] is False, expected
        assert expected in failed["error"]


def test_email_failures_redact_the_smtp_password(monkeypatch):
    _email_config(monkeypatch)

    class FailingSMTP:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def ehlo(self):
            pass

        def starttls(self, context=None):
            pass

        def login(self, user, password):
            raise RuntimeError(f"535 auth failed for {user} / {password}")

    monkeypatch.setattr(notify.smtplib, "SMTP", FailingSMTP)

    failed = notify.send("x", "y")

    assert failed["sent"] is False
    assert "smtp-secret-pass" not in failed["error"]
    assert "***" in failed["error"]


def test_email_subject_and_body_redact_configured_secrets(monkeypatch):
    _email_config(monkeypatch)
    FakeSMTP = _fake_smtp()
    monkeypatch.setattr(notify.smtplib, "SMTP", FakeSMTP)

    result = notify.send("job_failed", "Upload failed with smtp-secret-pass")

    assert result["sent"] is True
    message = FakeSMTP.instances[0].message
    assert "smtp-secret-pass" not in message["Subject"]
    assert "smtp-secret-pass" not in message.get_content()
    assert "***" in message.get_content()


# --------------------------------------------------------------------------- #
# durable outbox, retry, dedupe and dispatcher                                #
# --------------------------------------------------------------------------- #

def test_failed_notification_is_queued_and_retried_until_success(monkeypatch):
    _email_config(monkeypatch)
    monkeypatch.setattr(config, "NOTIFY_MAX_ATTEMPTS", 3)
    monkeypatch.setattr(config, "NOTIFY_RETRY_BASE_SECONDS", 60)
    clock = ["2026-12-21T10:00:00Z"]
    monkeypatch.setattr(notify.db, "now_utc", lambda: clock[0])
    FakeSMTP = _fake_smtp()

    class FlakySMTP(FakeSMTP):
        login_attempts = 0

        def login(self, user, password):
            FlakySMTP.login_attempts += 1
            if FlakySMTP.login_attempts == 1:
                raise RuntimeError("temporary SMTP outage")
            super().login(user, password)

    monkeypatch.setattr(notify.smtplib, "SMTP", FlakySMTP)

    first = notify.send("job_failed", "Job #7 failed")

    assert first["sent"] is False
    assert first["queued"] is True and first["will_retry"] is True
    assert first["attempts"] == 1
    assert first["next_attempt_at"] == "2026-12-21T10:01:00Z"
    assert notify.queue_summary()["pending"] == 1

    assert notify.deliver_pending(now="2026-12-21T10:00:30Z") == []

    retried = notify.deliver_pending(now="2026-12-21T10:01:00Z")

    assert retried and retried[0]["sent"] is True
    assert retried[0]["channel"] == "email"
    summary = notify.queue_summary()
    assert summary["pending"] == 0 and summary["sent"] == 1 and summary["failed"] == 0


def test_notification_is_marked_failed_after_max_attempts(monkeypatch):
    _email_config(monkeypatch)
    monkeypatch.setattr(config, "NOTIFY_MAX_ATTEMPTS", 2)
    monkeypatch.setattr(config, "NOTIFY_RETRY_BASE_SECONDS", 30)
    clock = ["2026-12-21T10:00:00Z"]
    monkeypatch.setattr(notify.db, "now_utc", lambda: clock[0])
    FakeSMTP = _fake_smtp()

    class BrokenSMTP(FakeSMTP):
        def login(self, user, password):
            raise RuntimeError("auth rejected")

    monkeypatch.setattr(notify.smtplib, "SMTP", BrokenSMTP)

    first = notify.send("job_failed", "boom")
    assert first["queued"] is True and first["next_attempt_at"] == "2026-12-21T10:00:30Z"

    second = notify.deliver_pending(now="2026-12-21T10:00:30Z")

    assert second and second[0]["sent"] is False
    assert second[0]["queued"] is False and second[0]["will_retry"] is False
    assert second[0]["attempts"] == 2
    summary = notify.queue_summary()
    assert summary["pending"] == 0 and summary["failed"] == 1
    assert "auth rejected" in summary["last_error"]
    assert notify.deliver_pending(now="2026-12-21T12:00:00Z") == []


def test_configuration_errors_are_not_retried(monkeypatch):
    _email_config(monkeypatch, NOTIFY_SMTP_HOST="")

    result = notify.send("x", "y")

    assert result["sent"] is False and result["queued"] is False
    assert "NOTIFY_SMTP_HOST" in result["error"]
    assert notify.queue_summary()["pending"] == 0
    assert notify.queue_summary()["failed"] == 1
    assert notify.deliver_pending(now="2026-12-21T11:00:00Z") == []


def test_dedupe_cooldown_suppresses_repeated_worker_errors(monkeypatch):
    _email_config(monkeypatch)
    clock = ["2026-12-21T10:00:00Z"]
    monkeypatch.setattr(notify.db, "now_utc", lambda: clock[0])
    FakeSMTP = _fake_smtp()
    monkeypatch.setattr(notify.smtplib, "SMTP", FakeSMTP)

    first = notify.send("worker_error", "boom", dedupe_key="worker_error",
                        cooldown_seconds=900)
    second = notify.send("worker_error", "boom again", dedupe_key="worker_error",
                         cooldown_seconds=900)

    assert first["sent"] is True
    assert second == {"sent": False, "channel": "email", "skipped": True,
                      "deduplicated": True}
    assert len(FakeSMTP.instances) == 1

    clock[0] = "2026-12-21T10:15:01Z"
    third = notify.send("worker_error", "boom later", dedupe_key="worker_error",
                        cooldown_seconds=900)
    assert third["sent"] is True
    assert len(FakeSMTP.instances) == 2


def test_stale_sending_notification_is_reclaimed(monkeypatch):
    _email_config(monkeypatch)
    clock = ["2026-12-21T10:00:00Z"]
    monkeypatch.setattr(notify.db, "now_utc", lambda: clock[0])
    FakeSMTP = _fake_smtp()
    monkeypatch.setattr(notify.smtplib, "SMTP", FakeSMTP)
    notification_id = notify._enqueue(
        "job_failed", "[Dumm-E] boom", level="error", job_id=None, details=None,
        channel="email", dedupe_key=None, cooldown_seconds=0, claimed=True,
        now=clock[0])
    assert notify.queue_summary()["pending"] == 1

    assert notify.deliver_pending(now="2026-12-21T10:04:00Z") == []

    results = notify.deliver_pending(now="2026-12-21T10:06:00Z")

    assert results and results[0]["sent"] is True
    assert notification_id > 0
    assert notify.queue_summary()["sent"] == 1 and notify.queue_summary()["pending"] == 0


def test_notification_dispatcher_runs_in_background_and_closes():
    called = threading.Event()
    calls = []

    def deliver():
        calls.append(1)
        called.set()
        return []

    dispatcher = daemon.NotificationDispatcher(deliver=deliver, interval=0.01)
    try:
        assert called.wait(2.0)
    finally:
        dispatcher.close()
    assert not dispatcher._thread.is_alive()
    count = len(calls)
    time.sleep(0.05)
    assert len(calls) <= count + 1


def test_outbox_rows_redact_secrets_and_old_delivered_rows_are_pruned(monkeypatch):
    import db

    _email_config(monkeypatch)
    FakeSMTP = _fake_smtp()
    monkeypatch.setattr(notify.smtplib, "SMTP", FakeSMTP)

    result = notify.send(
        "job_failed",
        "Upload failed with smtp-secret-pass",
        job_id=7,
        details={"nested": {"reason": "smtp-secret-pass"}, "items": ["smtp-secret-pass"]})
    assert result["sent"] is True

    conn = db.connect()
    try:
        row = conn.execute("SELECT message, details_json FROM notifications").fetchone()
        assert "smtp-secret-pass" not in row["message"]
        assert "smtp-secret-pass" not in row["details_json"]
        assert "***" in row["message"] and "***" in row["details_json"]
        with conn:
            conn.execute(
                "INSERT INTO notifications"
                " (event, level, message, channel, status, attempts, created_at,"
                "  updated_at, sent_at)"
                " VALUES ('old_sent', 'info', 'm', 'email', 'sent', 1,"
                " '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')")
            conn.execute(
                "INSERT INTO notifications"
                " (event, level, message, channel, status, attempts, created_at,"
                "  updated_at)"
                " VALUES ('old_failed', 'error', 'm', 'email', 'failed', 6,"
                " '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')")
            conn.execute(
                "INSERT INTO notifications"
                " (event, level, message, channel, status, attempts, created_at,"
                "  updated_at)"
                " VALUES ('fresh_pending', 'info', 'm', 'email', 'pending', 0,"
                " '2026-12-20T00:00:00Z', '2026-12-20T00:00:00Z')")
    finally:
        conn.close()

    deleted = notify.prune_outbox(now="2026-12-21T10:00:00Z")
    assert deleted == 2
    conn = db.connect()
    try:
        events = {row[0] for row in conn.execute("SELECT event FROM notifications")}
    finally:
        conn.close()
    assert "old_sent" not in events and "old_failed" not in events
    assert "fresh_pending" in events and "job_failed" in events
    assert notify.prune_outbox(days=0, now="2026-12-21T10:00:00Z") == 0


def test_email_channel_sends_deck_activated_notification(monkeypatch):
    _email_config(monkeypatch)
    FakeSMTP = _fake_smtp()
    monkeypatch.setattr(notify.smtplib, "SMTP", FakeSMTP)

    result = notify.send(
        "deck_activated",
        "Rate deck 'BTCL TNT 02/02/2027' (#412) is now active on 'BTCL TNT TRUNK' "
        "(previously deck #203).",
        level="info", job_id=36,
        details={"deck_id": 412, "deck_name": "BTCL TNT 02/02/2027",
                 "trunk_id": 87, "trunk_name": "BTCL TNT TRUNK",
                 "previous_deck_id": 203,
                 "activated_at": "2026-12-23T00:00:00Z",
                 "reload_pushed": True})

    assert result["sent"] is True and result["channel"] == "email"
    message = FakeSMTP.instances[0].message
    assert message["Subject"].startswith("[Dumm-E] deck activated:")
    assert "BTCL TNT 02/02/2027" in message["Subject"]
    body = message.get_content()
    assert "Event:" in body and "Rate deck activated" in body
    assert "Level:" in body and "Info" in body
    assert "BTCL TNT TRUNK" in body
    assert "Previous deck:" in body and "#203" in body
    assert "Deck ID:" in body and "#412" in body
    assert "Activated at:" in body and "23 Dec 2026 · 00:00 UTC" in body
    assert "Reload pushed:" in body and "Yes" in body
    assert "ordered" not in body


def test_deliver_now_false_queues_without_smtp(monkeypatch):
    _email_config(monkeypatch)
    FakeSMTP = _fake_smtp()
    monkeypatch.setattr(notify.smtplib, "SMTP", FakeSMTP)

    queued = notify.send("test_email", "queued only", deliver_now=False)
    assert queued["queued"] is True and queued["pending"] is True
    assert FakeSMTP.instances == []
    assert notify.queue_summary()["pending"] == 1

    delivered = notify.deliver_pending()
    assert delivered and delivered[0]["sent"] is True
    assert len(FakeSMTP.instances) == 1
    assert "queued only" in FakeSMTP.instances[0].message.get_content()
