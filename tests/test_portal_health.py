"""Portal API contract health: probe persistence, state transitions, alerts and fail-safe gate."""
import json
import pathlib
import re
import sys

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import assignments
import config
import daemon
import dumm_e
import notify
import portal_health
import worker
import worker_check
from portal import PortalContractError
from webapp import security
from webapp.app import create_app


class FakeCanaryPortal:
    def __init__(self, *, failure=None, active=203, rate_count=10):
        self.failure = failure
        self.active = active
        self.rate_count = rate_count
        self.assigned = []
        self.trunk_state = {"id": 87, "name": "BTCL TNT TRUNK", "rate_deck_id": active}

    def _maybe_fail(self, name):
        if self.failure and self.failure[0] == name:
            raise self.failure[1]

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def list_carriers(self):
        self._maybe_fail("list_carriers")
        return [{"id": 59, "name": "BTCL Carrier"}]

    def list_decks(self):
        self._maybe_fail("list_decks")
        return [{"deck_id": self.active, "name": "deck"}] if self.active else []

    def list_trunks(self, carrier_id=None):
        self._maybe_fail("list_trunks")
        return [{"id": 87, "name": "BTCL TNT TRUNK", "rate_deck_id": self.active}]

    def get_trunk(self, trunk_id):
        self._maybe_fail("get_trunk")
        return dict(self.trunk_state)

    def get_trunk_active_deck_id(self, trunk_id):
        return self.get_trunk(trunk_id).get("rate_deck_id")

    def get_deck(self, deck_id):
        self._maybe_fail("get_deck")
        return {"id": deck_id, "name": "deck", "rate_count": self.rate_count,
                "enabled": True}

    def get_deck_row_count(self, deck_id):
        return int(self.rate_count)

    def probe_rates(self, deck_id, *, limit=1):
        self._maybe_fail("probe_rates")
        return "1 rate(s)"

    def get_deck_rows(self, deck_id):
        return [{"prefix": "1201200", "inter_rate": "0.001", "intra_rate": "0.001"}]

    def assign_rate_deck(self, trunk_id, deck_id, *, inbound=False, trunk=None):
        self._maybe_fail("assign_rate_deck")
        self.assigned.append((trunk_id, deck_id))
        self.trunk_state = {**self.trunk_state, "rate_deck_id": deck_id}
        return {"id": trunk_id, "rate_deck_id": deck_id}


def _failure(method, kind="unreachable", status=503):
    return (method, PortalContractError(
        f"{method} failed ({status})", action=method, method="GET",
        path=f"{method.replace('_', '-')}/1", status=status, kind=kind))


@pytest.fixture
def sent(monkeypatch):
    monkeypatch.setattr(config, "PORTAL_HEALTH_ENABLED", True)
    monkeypatch.setattr(config, "PORTAL_HEALTH_INTERVAL_SECONDS", 600)
    monkeypatch.setattr(config, "PORTAL_HEALTH_FAILURE_THRESHOLD", 2)
    monkeypatch.setattr(config, "PORTAL_HEALTH_REMINDER_SECONDS", 3600)
    monkeypatch.setattr(config, "PORTAL_HEALTH_URGENT_HOURS", 4)
    monkeypatch.setattr(config, "PORTAL_HEALTH_TRUNK_NAME", "BTCL TNT TRUNK")
    monkeypatch.setattr(config, "PORTAL_HEALTH_PAUSE_ON_BROKEN", True)
    monkeypatch.setattr(config, "PORTAL_PRECHECK_MINUTES", (30, 10))
    events = []
    monkeypatch.setattr(notify, "send",
                        lambda event, message, **kw: events.append(
                            (event, message, kw)) or {"sent": True})
    return events


def test_probe_persists_healthy_checks_without_alerting(sent):
    result = portal_health.run_probe(FakeCanaryPortal(), now="2026-12-21T10:00:00Z")

    summary = portal_health.summary()
    assert result["status"] == portal_health.OK
    assert summary["status"] == portal_health.OK
    names = {check["name"] for check in summary["checks"]}
    assert {"list_carriers", "list_decks", "list_trunks", "get_trunk",
            "get_deck", "deck_shape", "rates_sample"} <= names
    assert sent == []


def test_transient_failure_degrades_then_breaks_and_recovers(sent):
    broken = FakeCanaryPortal(failure=_failure("list_trunks", "unreachable", 503))

    first = portal_health.run_probe(broken, now="2026-12-21T10:00:00Z")
    assert first["status"] == portal_health.DEGRADED
    assert sent == []

    second = portal_health.run_probe(broken, now="2026-12-21T10:10:00Z")
    assert second["status"] == portal_health.BROKEN
    assert [event for event, _message, _kw in sent] == ["portal_api_broken"]
    event, message, kw = sent[0]
    assert "list_trunks" in message
    assert "unreachable" in message
    assert kw["details"]["failing"][0]["kind"] == "unreachable"

    third = portal_health.run_probe(broken, now="2026-12-21T10:20:00Z")
    assert third["status"] == portal_health.BROKEN
    assert len(sent) == 1

    reminder = portal_health.run_probe(broken, now="2026-12-21T11:10:00Z")
    assert reminder["status"] == portal_health.BROKEN
    assert len(sent) == 2
    assert sent[1][0] == "portal_api_broken"

    recovered = portal_health.run_probe(FakeCanaryPortal(), now="2026-12-21T12:00:00Z")
    assert recovered["status"] == portal_health.OK
    assert sent[2][0] == "portal_api_recovered"
    assert portal_health.blocks_mutations() is False


def test_definitive_contract_change_breaks_immediately(sent):
    portal = FakeCanaryPortal(failure=_failure("get_trunk", "endpoint_moved", 404))

    result = portal_health.run_probe(portal, now="2026-12-21T10:00:00Z")

    assert result["status"] == portal_health.BROKEN
    assert sent[0][0] == "portal_api_broken"
    failing = portal_health.summary()["failing"][0]
    assert failing["kind"] == "endpoint_moved"
    assert failing["http_status"] == 404
    assert failing["endpoint"] == "get-trunk/1"
    assert portal_health.blocks_mutations() is True


def test_urgent_alert_when_an_activation_is_due_soon(sent):
    assignments.schedule(deck_id=412, deck_name="BTCL TNT 12/21/2026", trunk_id=87,
                         trunk_name="BTCL TNT TRUNK", run_at="2026-12-21T11:00:00Z")
    portal = FakeCanaryPortal(failure=_failure("list_trunks", "endpoint_moved", 404))

    result = portal_health.run_probe(portal, now="2026-12-21T10:00:00Z")

    assert result["status"] == portal_health.BROKEN
    assert result["urgent"] is True
    assert sent[0][0] == "portal_api_urgent"
    assert "Scheduled activation at risk" in sent[0][1]
    risk = sent[0][2]["details"]["scheduled_at_risk"]
    assert risk and risk[0]["deck_id"] == 412 and risk[0]["trunk_name"] == "BTCL TNT TRUNK"


def test_precheck_windows_probe_once_at_30_and_10_minutes(sent):
    assignments.schedule(deck_id=412, deck_name="D", trunk_id=87,
                         trunk_name="BTCL TNT TRUNK", run_at="2026-12-21T10:20:00Z")

    first = portal_health.precheck_due(now="2026-12-21T10:00:00Z")
    assert [item["window_minutes"] for item in first] == [30]
    portal_health.mark_prechecks(first, now="2026-12-21T10:00:00Z")
    assert portal_health.precheck_due(now="2026-12-21T10:00:00Z") == []

    second = portal_health.precheck_due(now="2026-12-21T10:12:00Z")
    assert [item["window_minutes"] for item in second] == [10]
    portal_health.mark_prechecks(second, now="2026-12-21T10:12:00Z")
    assert portal_health.precheck_due(now="2026-12-21T10:12:00Z") == []
    assert portal_health.precheck_due(now="2026-12-21T10:25:00Z") == []


def test_daemon_probe_pauses_work_then_resumes_after_recovery(sent):
    assignments.schedule(deck_id=412, deck_name="D", trunk_id=87,
                         trunk_name="BTCL TNT TRUNK", run_at="2026-12-21T10:00:00Z")
    broken = FakeCanaryPortal(failure=_failure("list_trunks", "endpoint_moved", 404))

    report = daemon.tick(portal_factory=lambda: broken, now="2026-12-21T10:00:00Z")
    assert report["portal_health"]["status"] == portal_health.BROKEN
    assert report["portal_blocked"] is True
    assert report["assignments"] == []
    pending = assignments.list_all(status=assignments.PENDING)
    assert len(pending) == 1
    assert [event for event, _message, _kw in sent] == ["portal_api_urgent"]

    def no_portal():
        raise AssertionError("paused tick must not open the portal")

    paused = daemon.tick(portal_factory=no_portal, now="2026-12-21T10:01:00Z")
    assert paused["portal_blocked"] is True
    assert paused["assignments"] == []
    assert len(assignments.list_all(status=assignments.PENDING)) == 1

    healthy = FakeCanaryPortal()
    resumed = daemon.tick(portal_factory=lambda: healthy, now="2026-12-21T10:10:00Z")
    assert resumed["portal_health"]["status"] == portal_health.OK
    assert resumed["assignments"][0]["status"] == assignments.DONE
    assert healthy.assigned == [(87, 412)]
    assert assignments.list_all(status=assignments.DONE)
    events = [event for event, _message, _kw in sent]
    assert "portal_api_recovered" in events
    assert events[-1] == "deck_activated"


def test_idle_tick_runs_the_canary_on_startup_and_interval(sent):
    opens = []

    class Counting:
        def __init__(self):
            self.fake = FakeCanaryPortal()

        def __enter__(self):
            opens.append(1)
            return self.fake

        def __exit__(self, *_exc):
            return False

    first = daemon.tick(portal_factory=Counting, now="2026-12-21T10:00:00Z")
    assert first["portal_health"]["status"] == portal_health.OK
    assert len(opens) == 1

    daemon.tick(portal_factory=lambda: (_ for _ in ()).throw(AssertionError("no portal")),
                now="2026-12-21T10:01:00Z")
    daemon.tick(portal_factory=Counting, now="2026-12-21T10:10:00Z")
    assert len(opens) == 2


def test_daemon_pre_activation_window_triggers_probe(sent):
    assignments.schedule(deck_id=412, deck_name="D", trunk_id=87,
                         trunk_name="BTCL TNT TRUNK", run_at="2026-12-21T10:20:00Z")
    opens = []

    class Counting:
        def __enter__(self):
            opens.append(1)
            return FakeCanaryPortal()

        def __exit__(self, *_exc):
            return False

    first = daemon.tick(portal_factory=Counting, now="2026-12-21T10:00:00Z")
    assert first["portal_health"]["status"] == portal_health.OK
    assert len(opens) == 1

    daemon.tick(portal_factory=lambda: (_ for _ in ()).throw(
        AssertionError("no probe between the 30 and 10 minute windows")),
        now="2026-12-21T10:05:00Z")
    assert len(opens) == 1

    second = daemon.tick(portal_factory=Counting, now="2026-12-21T10:12:00Z")
    assert second["portal_health"]["status"] == portal_health.OK
    assert len(opens) == 2


def test_definitive_assignment_failure_is_not_retried_and_marks_health(sent):
    assignments.schedule(deck_id=412, deck_name="D", trunk_id=87,
                         trunk_name="BTCL TNT TRUNK", run_at="2026-12-01T00:00:00Z")
    portal = FakeCanaryPortal(failure=_failure("assign_rate_deck", "endpoint_moved", 404))

    results = worker.run_due(portal, now="2026-12-02T00:00:00Z")

    row = assignments.list_all()[0]
    assert results and results[0]["status"] == assignments.FAILED
    assert row["status"] == assignments.FAILED
    assert row["attempts"] == 1
    assert "endpoint moved" in row["last_error"]
    assert portal_health.current_status() == portal_health.BROKEN


def test_status_json_includes_portal_api_and_fails_when_broken(sent, monkeypatch, capsys):
    monkeypatch.setattr(dumm_e.scheduler, "task_status", lambda: None)
    monkeypatch.setattr(dumm_e.scheduler, "worker_health", lambda _status: ("ok", "ran 1m ago"))
    portal_health.record_checks([
        {"name": "get_trunk", "ok": False, "required": True, "kind": "endpoint_moved",
         "detail": "404", "method": "GET", "endpoint": "carrier-trunks/{id}", "status": 404},
    ], now="2026-12-21T10:00:00Z")

    assert dumm_e.main(["--status", "--json"]) == 1

    payload = json.loads(capsys.readouterr().out)
    assert payload["portal_api"]["status"] == "broken"
    assert payload["portal_api"]["failing"][0]["kind"] == "endpoint_moved"


def test_worker_check_reports_broken_portal_api(sent):
    portal_health.record_checks([
        {"name": "get_trunk", "ok": False, "required": True, "kind": "schema",
         "detail": "missing rate_deck_id", "method": "GET",
         "endpoint": "carrier-trunks/{id}"},
    ], now="2026-12-21T10:00:00Z")

    check = worker_check._portal_health_check()

    assert check.name == "Portal API"
    assert check.level == worker_check.FAIL
    assert "Portal API broken" in check.detail
    assert "response shape differed" in check.detail


def test_system_page_shows_portal_health_card_and_banner(sent, monkeypatch):
    password_hash = security.hash_password("s3cret")
    monkeypatch.setattr(config, "WEB_USERNAME", "admin")
    monkeypatch.setattr(config, "WEB_PASSWORD_HASH", password_hash)
    monkeypatch.setattr(config, "WEB_SECRET_KEY", "test-secret-key")
    monkeypatch.setattr(config, "WEB_COOKIE_SECURE", False)
    monkeypatch.setattr(security, "login_throttle", security.LoginThrottle())
    portal_health.record_checks([
        {"name": "get_trunk", "ok": False, "required": True, "kind": "endpoint_moved",
         "detail": "404", "method": "GET", "endpoint": "carrier-trunks/{id}", "status": 404},
    ], now="2026-12-21T10:00:00Z")
    client = TestClient(create_app(), follow_redirects=False)
    page = client.get("/login")
    token = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)
    assert client.post("/login", data={"username": "admin", "password": "s3cret",
                                       "csrf_token": token}).status_code == 303

    system = client.get("/settings")
    assert "Portal API health" in system.text
    assert "Portal API broken" in system.text
    assert "endpoint moved or method changed" in system.text
    assert "Worker operations are paused" in system.text

    dashboard = client.get("/dashboard")
    assert "Portal API broken" in dashboard.text
    assert "View portal health" in dashboard.text


def test_live_operation_failure_survives_a_passing_canary(sent):
    portal_health.run_probe(FakeCanaryPortal(), now="2026-12-21T10:00:00Z")
    assert sent == []

    broken = portal_health.note_operation_failure(
        kind="schema", method="POST", path="rate-decks/203/rates/import",
        status=200, detail="result missing errors", now="2026-12-21T10:01:00Z")
    assert broken["status"] == portal_health.BROKEN
    assert [event for event, _m, _kw in sent] == ["portal_api_broken"]

    still_broken = portal_health.run_probe(FakeCanaryPortal(), now="2026-12-21T10:10:00Z")
    assert still_broken["status"] == portal_health.BROKEN
    assert still_broken["notified"] is None
    names = {check["name"] for check in portal_health.summary()["checks"]}
    assert "operation:POST:rate-decks/{id}/rates/import" in names
    assert [event for event, _m, _kw in sent] == ["portal_api_broken"]

    cleared = portal_health.clear_operation_failure(
        method="POST", path="rate-decks/203/rates/import", now="2026-12-21T10:11:00Z")
    assert cleared["status"] == portal_health.OK
    assert [event for event, _m, _kw in sent][-1] == "portal_api_recovered"
    assert all(not name.startswith("operation:") for name in
               {check["name"] for check in portal_health.summary()["checks"]})


def test_live_operation_failure_expires_after_ttl(sent, monkeypatch):
    monkeypatch.setattr(config, "PORTAL_HEALTH_OPERATION_TTL_SECONDS", 60)
    portal_health.run_probe(FakeCanaryPortal(), now="2026-12-21T10:00:00Z")
    portal_health.note_operation_failure(
        kind="endpoint_moved", method="POST", path="rate-decks/203/rates/import",
        status=404, detail="gone", now="2026-12-21T10:00:30Z")
    assert portal_health.current_status() == portal_health.BROKEN

    expired = portal_health.run_probe(FakeCanaryPortal(), now="2026-12-21T10:05:00Z")
    assert expired["status"] == portal_health.OK
    assert [event for event, _m, _kw in sent][-1] == "portal_api_recovered"


def test_degraded_then_broken_again_alerts_within_reminder_window(sent):
    portal_health.run_probe(
        FakeCanaryPortal(failure=_failure("list_trunks", "endpoint_moved", 404)),
        now="2026-12-21T10:00:00Z")
    assert [event for event, _m, _kw in sent] == ["portal_api_broken"]

    degraded_portal = FakeCanaryPortal(failure=_failure("list_carriers", "unreachable", 503))
    first = portal_health.run_probe(degraded_portal, now="2026-12-21T10:05:00Z")
    assert first["status"] == portal_health.DEGRADED
    assert len(sent) == 1

    second = portal_health.run_probe(degraded_portal, now="2026-12-21T10:07:00Z")
    assert second["status"] == portal_health.BROKEN
    assert len(sent) == 2
    assert [event for event, _m, _kw in sent] == ["portal_api_broken", "portal_api_broken"]


def test_transport_failure_from_a_live_operation_is_recorded(sent):
    import requests

    assignments.schedule(deck_id=412, deck_name="D", trunk_id=87,
                         trunk_name="BTCL TNT TRUNK", run_at="2026-12-01T00:00:00Z")
    error = requests.ConnectionError("down")
    error.method = "PATCH"
    error.path = "carrier-trunks/87"
    portal = FakeCanaryPortal(failure=("assign_rate_deck", error))

    first = worker.run_due(portal, now="2026-12-02T00:00:00Z")
    assert first and first[0]["status"] == assignments.FAILED
    summary = portal_health.summary()
    assert any(check["name"] == "operation:PATCH:carrier-trunks/{id}"
               for check in summary["checks"])
    assert summary["status"] == portal_health.DEGRADED

    second = worker.run_due(portal, now="2026-12-02T01:00:00Z")
    assert second and second[0]["status"] == assignments.FAILED
    assert portal_health.current_status() == portal_health.BROKEN


def test_status_exit_code_ignores_stale_broken_when_health_disabled(sent, monkeypatch, capsys):
    monkeypatch.setattr(dumm_e.scheduler, "task_status", lambda: None)
    monkeypatch.setattr(dumm_e.scheduler, "worker_health", lambda _status: ("ok", "ran 1m ago"))
    portal_health.record_checks([
        {"name": "get_trunk", "ok": False, "required": True, "kind": "endpoint_moved",
         "detail": "404", "method": "GET", "endpoint": "carrier-trunks/{id}", "status": 404},
    ], now="2026-12-21T10:00:00Z")
    monkeypatch.setattr(config, "PORTAL_HEALTH_ENABLED", False)

    assert dumm_e.main(["--status", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["portal_api"]["status"] == "broken"
    assert payload["portal_api"]["enabled"] is False


def test_precheck_windows_can_be_disabled_and_reschedule_reenables_them(sent, monkeypatch):
    assert config._precheck_minutes("") == ()
    assert config._precheck_minutes("0") == ()
    assert config._precheck_minutes("30, bogus, 10, 10") == (30, 10)

    monkeypatch.setattr(config, "PORTAL_PRECHECK_MINUTES", ())
    assignments.schedule(deck_id=412, deck_name="D", trunk_id=87,
                         trunk_name="BTCL TNT TRUNK", run_at="2026-12-21T10:20:00Z")
    assert portal_health.precheck_due(now="2026-12-21T10:00:00Z") == []

    monkeypatch.setattr(config, "PORTAL_PRECHECK_MINUTES", (30, 10))
    first = portal_health.precheck_due(now="2026-12-21T10:00:00Z")
    assert [item["window_minutes"] for item in first] == [30]
    portal_health.mark_prechecks(first, now="2026-12-21T10:00:00Z")
    assert portal_health.precheck_due(now="2026-12-21T10:00:00Z") == []

    conn = assignments.connect()
    try:
        with conn:
            conn.execute("UPDATE assignments SET run_at=? WHERE id=?",
                         ("2026-12-21T12:00:00Z", first[0]["assignment_id"]))
    finally:
        conn.close()
    rescheduled = portal_health.precheck_due(now="2026-12-21T11:35:00Z")
    assert [item["window_minutes"] for item in rescheduled] == [30]
    portal_health.mark_prechecks(rescheduled, now="2026-12-21T11:35:00Z")
    assert portal_health.precheck_due(now="2026-12-21T11:35:00Z") == []


def test_precheck_markers_are_cleaned_when_assignment_is_no_longer_pending(sent):
    assignment_id = assignments.schedule(
        deck_id=412, deck_name="D", trunk_id=87,
        trunk_name="BTCL TNT TRUNK", run_at="2026-12-21T10:20:00Z")
    markers = portal_health.precheck_due(now="2026-12-21T10:00:00Z")
    portal_health.mark_prechecks(markers, now="2026-12-21T10:00:00Z")
    conn = assignments.connect()
    try:
        with conn:
            conn.execute("UPDATE assignments SET status='done' WHERE id=?", (assignment_id,))
        keys = [row[0] for row in conn.execute(
            "SELECT key FROM settings WHERE key LIKE 'portal_precheck:%'").fetchall()]
    finally:
        conn.close()
    assert keys
    assert portal_health.precheck_due(now="2026-12-21T10:05:00Z") == []
    conn = assignments.connect()
    try:
        keys = [row[0] for row in conn.execute(
            "SELECT key FROM settings WHERE key LIKE 'portal_precheck:%'").fetchall()]
    finally:
        conn.close()
    assert keys == []


def test_system_page_collapses_healthy_portal_checks(sent, monkeypatch):
    portal_health.run_probe(FakeCanaryPortal(), now="2026-12-21T10:00:00Z")
    password_hash = security.hash_password("s3cret")
    monkeypatch.setattr(config, "WEB_USERNAME", "admin")
    monkeypatch.setattr(config, "WEB_PASSWORD_HASH", password_hash)
    monkeypatch.setattr(config, "WEB_SECRET_KEY", "test-secret-key")
    monkeypatch.setattr(config, "WEB_COOKIE_SECURE", False)
    monkeypatch.setattr(security, "login_throttle", security.LoginThrottle())
    client = TestClient(create_app(), follow_redirects=False)
    page = client.get("/login")
    token = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)
    assert client.post("/login", data={"username": "admin", "password": "s3cret",
                                       "csrf_token": token}).status_code == 303

    system = client.get("/settings").text
    assert "checks passing." in system
    assert "Show all" in system and "passing)" in system
