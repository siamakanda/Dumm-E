"""Overdue scheduled-activation email: sent after grace when a deck is not active."""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import assignments
import config
import daemon
import db
import notify
import portal_health
import worker


def _schedule(run_at, *, job_id=None, deck_id=412, deck_name="D"):
    return assignments.schedule(
        job_id=job_id, deck_id=deck_id, deck_name=deck_name, trunk_id=87,
        trunk_name="BTCL TNT TRUNK", run_at=run_at)


def _capture(monkeypatch):
    notices = []

    def fake_send(event, message, **kwargs):
        notices.append((event, message, kwargs))
        return {}

    monkeypatch.setattr(notify, "send", fake_send)
    return notices


def test_pending_assignment_alerts_only_after_the_grace_window(monkeypatch):
    aid = _schedule("2026-12-24T12:00:00Z")
    notices = _capture(monkeypatch)

    assert worker.notify_overdue_assignments("2026-12-24T12:04:59Z") == []
    assert notices == []

    overdue = worker.notify_overdue_assignments("2026-12-24T12:05:00Z")
    assert [item["assignment_id"] for item in overdue] == [aid]
    assert len(notices) == 1
    event, message, kwargs = notices[0]
    assert event == "scheduled_activation_overdue"
    assert "deck 'D' (#412)" in message and "BTCL TNT TRUNK" in message
    assert "due at 2026-12-24T12:00:00Z but the deck is not active" in message
    assert "worker was unavailable" in message
    assert kwargs["dedupe_key"] == (
        f"assignment_overdue:{aid}:2026-12-24T12:00:00Z")
    assert kwargs["cooldown_seconds"] >= 24 * 3600
    details = kwargs["details"]
    assert details["assignment_id"] == aid and details["deck_id"] == 412
    assert details["status"] == assignments.PENDING
    assert details["run_at"] == "2026-12-24T12:00:00Z"
    assert details["dashboard_job_id"] is None


def test_grace_period_is_configurable(monkeypatch):
    _schedule("2026-12-24T12:00:00Z")
    notices = _capture(monkeypatch)
    monkeypatch.setattr(config, "ASSIGN_OVERDUE_GRACE_SECONDS", 60)

    assert worker.notify_overdue_assignments("2026-12-24T12:00:59Z") == []
    assert len(worker.notify_overdue_assignments("2026-12-24T12:01:00Z")) == 1
    assert notices


def test_completed_or_not_yet_due_assignment_does_not_alert(monkeypatch):
    done_id = _schedule("2026-12-24T12:00:00Z", deck_id=412)
    conn = assignments.connect()
    try:
        assignments.finish(done_id, assignments.DONE, conn=conn,
                           now="2026-12-24T12:00:05Z")
    finally:
        conn.close()
    _schedule("2026-12-24T12:10:00Z", deck_id=413)
    notices = _capture(monkeypatch)

    assert worker.notify_overdue_assignments("2026-12-24T12:06:00Z") == []
    assert notices == []


def test_portal_blocked_reason_is_included(monkeypatch):
    _schedule("2026-12-24T12:00:00Z")
    notices = _capture(monkeypatch)
    monkeypatch.setattr(portal_health, "blocks_mutations", lambda *_a, **_k: True)

    worker.notify_overdue_assignments("2026-12-24T12:06:00Z")

    message = notices[0][1]
    assert "Portal API health is blocking mutations" in message
    assert notices[0][2]["details"]["reason"].startswith("Portal API health")


def test_retry_pending_assignment_reports_last_error_and_next_retry(monkeypatch):
    aid = _schedule("2026-12-24T12:00:00Z")
    conn = assignments.connect()
    try:
        assignments.finish(aid, assignments.PENDING, error="connection reset",
                           next_attempt_at="2026-12-24T13:00:00Z", conn=conn,
                           now="2026-12-24T12:00:05Z")
    finally:
        conn.close()
    notices = _capture(monkeypatch)
    monkeypatch.setattr(portal_health, "blocks_mutations", lambda *_a, **_k: False)

    worker.notify_overdue_assignments("2026-12-24T12:06:00Z")

    message = notices[0][1]
    assert "Last activation attempt failed: connection reset" in message
    assert "Next retry is scheduled for 2026-12-24T13:00:00Z" in message
    details = notices[0][2]["details"]
    assert details["error"] == "connection reset"
    assert details["next_attempt_at"] == "2026-12-24T13:00:00Z"


def test_beyond_max_lateness_is_left_to_the_missed_schedule_policy(monkeypatch):
    _schedule("2026-12-22T12:00:00Z")
    notices = _capture(monkeypatch)
    monkeypatch.setattr(portal_health, "blocks_mutations", lambda *_a, **_k: False)

    assert worker.notify_overdue_assignments("2026-12-24T12:00:01Z") == []
    assert notices == []


def test_repeated_ticks_are_deduplicated_by_notify(monkeypatch):
    _schedule("2026-12-24T12:00:00Z")
    monkeypatch.setattr(config, "NOTIFY_CHANNEL", "email")
    monkeypatch.setattr(portal_health, "blocks_mutations", lambda *_a, **_k: False)
    monkeypatch.setattr(notify, "_dispatch", lambda *a, **k: {"sent": True})

    first = worker.notify_overdue_assignments("2026-12-24T12:06:00Z")
    second = worker.notify_overdue_assignments("2026-12-24T12:06:15Z")

    assert len(first) == 1 and second == []
    conn = db.connect()
    try:
        count = conn.execute(
            "SELECT COUNT(*) FROM notifications WHERE event=?",
            ("scheduled_activation_overdue",)).fetchone()[0]
    finally:
        conn.close()
    assert count == 1


def test_daemon_tick_checks_overdue_even_when_portal_blocks_mutations(monkeypatch):
    aid = _schedule("2026-12-24T12:00:00Z")
    notices = _capture(monkeypatch)
    monkeypatch.setattr(portal_health, "blocks_mutations", lambda *_a, **_k: True)
    monkeypatch.setattr(portal_health, "current_status", lambda: "broken")
    monkeypatch.setattr(portal_health, "is_due", lambda *_a, **_k: False)
    monkeypatch.setattr(portal_health, "precheck_due", lambda *_a, **_k: [])

    report = daemon.tick(
        portal_factory=lambda: (_ for _ in ()).throw(AssertionError("no portal")),
        now="2026-12-24T12:06:00Z")

    assert report["portal_blocked"] is True
    assert [item["assignment_id"] for item in report["overdue"]] == [aid]
    assert notices and notices[0][0] == "scheduled_activation_overdue"


def test_overdue_event_uses_the_failures_email_category():
    assert notify._human_event("scheduled_activation_overdue") == (
        "Scheduled activation overdue")
    assert notify._EMAIL_EVENT_GROUPS["scheduled_activation_overdue"] == "failures"
