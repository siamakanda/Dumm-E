"""D8/M9: missed-schedule policy — under the limit runs, older fails for review."""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import assignments
import config
import db
import jobs
import notify
import worker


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


class RecordingPortal:
    def __init__(self):
        self.trunk = {"id": 87, "name": "BTCL TNT TRUNK", "rate_deck_id": 203}
        self.assigned = []
        self.reads = []

    def get_trunk(self, trunk_id):
        self.reads.append(trunk_id)
        return dict(self.trunk)

    def get_deck(self, deck_id):
        return {"id": deck_id, "enabled": True, "rate_count": 10}

    def assign_rate_deck(self, trunk_id, deck_id):
        self.assigned.append((trunk_id, deck_id))
        self.trunk["rate_deck_id"] = deck_id
        return {"id": trunk_id, "rate_deck_id": deck_id}


def _schedule(run_at, *, job_id=None, deck_id=412):
    return assignments.schedule(
        job_id=job_id, deck_id=deck_id, deck_name="D", trunk_id=87,
        trunk_name="BTCL TNT TRUNK", run_at=run_at)


def test_missed_older_than_24h_fails_without_touching_the_switch(monkeypatch):
    aid = _schedule("2026-12-13T23:59:59Z")
    portal = RecordingPortal()
    notices = []
    monkeypatch.setattr(
        notify, "send",
        lambda event, message, **kw: notices.append((event, message, kw)) or {})

    results = worker.run_due(portal, now="2026-12-15T00:00:00Z")

    assert len(results) == 1
    outcome = results[0]
    assert outcome["status"] == assignments.FAILED
    assert outcome["missed"] is True and outcome["will_retry"] is False
    assert "missed schedule by 24.0 hours" in outcome["error"]
    row = assignments.get(aid)
    assert row["status"] == assignments.FAILED
    assert row["next_attempt_at"] is None
    assert "missed schedule" in row["last_error"]
    assert portal.assigned == [] and portal.reads == []
    assert notices[0][0] == "assignment_missed"


def test_exactly_24h_late_still_runs(monkeypatch):
    aid = _schedule("2026-12-14T00:00:00Z")
    portal = RecordingPortal()

    results = worker.run_due(portal, now="2026-12-15T00:00:00Z")

    assert results[0]["status"] == assignments.DONE
    assert portal.assigned == [(87, 412)]
    assert assignments.get(aid)["status"] == assignments.DONE


def test_under_the_limit_runs_normally(monkeypatch):
    _schedule("2026-12-14T00:01:00Z")
    portal = RecordingPortal()

    results = worker.run_due(portal, now="2026-12-15T00:00:00Z")

    assert results[0]["status"] == assignments.DONE
    assert portal.assigned == [(87, 412)]


def test_24h_plus_one_second_is_failed(monkeypatch):
    _schedule("2026-12-14T00:00:00Z")
    portal = RecordingPortal()
    monkeypatch.setattr(notify, "send", lambda *_a, **_kw: {})

    results = worker.run_due(portal, now="2026-12-15T00:00:01Z")

    assert results[0]["status"] == assignments.FAILED
    assert results[0]["missed"] is True
    assert portal.assigned == []


def test_limit_is_configurable(monkeypatch):
    monkeypatch.setattr(config, "ASSIGN_MAX_LATENESS_HOURS", 1)
    _schedule("2026-12-14T21:59:00Z")
    portal = RecordingPortal()
    monkeypatch.setattr(notify, "send", lambda *_a, **_kw: {})

    results = worker.run_due(portal, now="2026-12-15T00:00:00Z")

    assert results[0]["status"] == assignments.FAILED
    assert results[0]["missed"] is True
    assert portal.assigned == []


def test_linked_dashboard_job_returns_to_uploaded_with_audit_and_notice(monkeypatch):
    _seed_trunk()
    job_id = jobs.create_job(status="scheduled", trunk_id=87)
    jobs.update_job_fields(job_id, requested_deck_name="D", switch_deck_id=412)
    aid = _schedule("2026-12-13T00:00:00Z", job_id=job_id)
    portal = RecordingPortal()
    notices = []
    monkeypatch.setattr(
        notify, "send",
        lambda event, message, **kw: notices.append((event, message, kw)) or {})

    results = worker.run_due(portal, now="2026-12-15T00:00:00Z")

    assert results[0]["missed"] is True
    assert jobs.get_job(job_id)["status"] == "uploaded"
    event = jobs.events_for(job_id)[-1]
    assert event["action"] == "missed_schedule"
    assert event["from_status"] == "scheduled" and event["to_status"] == "uploaded"
    assert f'"assignment_id": {aid}' in event["details_json"]
    assert notices[0][0] == "assignment_missed"
    assert notices[0][2]["job_id"] == job_id
    assert portal.assigned == []
