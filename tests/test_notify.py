"""D8/M10: failure/rollback notification channels and best-effort hooks."""
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import assignments
import config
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
