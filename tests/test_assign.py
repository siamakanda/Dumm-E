"""Scheduling and the due-assignment worker (the portal is faked, no network)."""
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import assignments
from scheduling import schedule_after_upload
import scheduling
from worker import run_due
import config
from ui import console


def setup_function():
    console.configure(unicode=False, color=False)


def teardown_function():
    console.configure(unicode=None, color=None)


class FakePortal:
    def __init__(self, *, trunk=None, deck=None, assign_error=None):
        self.trunk = trunk or {"id": 87, "name": "BTCL TNT TRUNK", "rate_deck_id": 203}
        self.deck = deck or {"id": 412, "enabled": True, "rate_count": 10}
        self.assign_error = assign_error
        self.assigned = []

    def get_deck(self, deck_id):
        return self.deck

    def get_trunk(self, trunk_id):
        return self.trunk

    def assign_rate_deck(self, trunk_id, deck_id, *, inbound=False, trunk=None):
        if self.assign_error:
            raise RuntimeError(self.assign_error)
        self.assigned.append((trunk_id, deck_id))
        self.trunk = {**self.trunk, "rate_deck_id": deck_id}
        return {"id": trunk_id, "rate_deck_id": deck_id}


def answers(*values):
    replies = iter(values)
    return lambda _question: next(replies)


def jobs():
    conn = assignments.connect()
    try:
        return [dict(row) for row in conn.execute("SELECT * FROM assignments ORDER BY id")]
    finally:
        conn.close()


def schedule(portal, reply="y", *, date="12/01/2026", now="2026-11-30T00:00:00Z", **kwargs):
    return schedule_after_upload(
        portal, deck_id=412, deck_name="BTCL TNT 12/01/2026",
        trunk={"id": 87, "name": "BTCL TNT TRUNK"}, effective_date="2026-12-01",
        ask=reply if callable(reply) else answers(reply),
        assign_date=date, now=now, **kwargs,
    )


# --- scheduling -------------------------------------------------------------

def test_schedules_a_future_job_without_touching_the_switch():
    portal = FakePortal()

    result = schedule(portal)

    assert result["status"] == assignments.PENDING
    assert portal.assigned == []
    row = jobs()[0]
    assert row["run_at"] == "2026-12-01T00:00:00Z"
    assert row["previous_deck_id"] is None      # captured only when the worker runs


def test_declining_the_prompt_schedules_nothing():
    portal = FakePortal()

    result = schedule_after_upload(
        portal, deck_id=412, deck_name="D", trunk={"id": 87, "name": "BTCL TNT TRUNK"},
        effective_date="2026-12-01", ask=answers("n"), now="2026-11-30T00:00:00Z",
    )

    assert result is None
    assert jobs() == []


def test_date_defaults_to_the_deck_effective_date():
    portal = FakePortal()

    schedule_after_upload(
        portal, deck_id=412, deck_name="D", trunk={"id": 87, "name": "T"},
        effective_date="2026-12-01", ask=answers("y", ""), now="2026-11-30T00:00:00Z",
    )

    # The date prompt is pre-filled with the effective date; an empty reply keeps it.
    assert jobs()[0]["run_at"] == "2026-12-01T00:00:00Z"


def test_a_past_date_assigns_immediately():
    portal = FakePortal()

    result = schedule(portal, date="12/01/2026", now="2026-12-02T00:00:00Z")

    assert result["status"] == assignments.DONE
    assert portal.assigned == [(87, 412)]
    assert jobs()[0]["status"] == assignments.DONE


def test_assign_now_skips_the_confirmation_prompt():
    portal = FakePortal()

    result = schedule(portal, reply="", date="12/01/2026", now="2026-12-02T00:00:00Z",
                      assign_now=True)

    assert result["status"] == assignments.DONE


def test_assign_now_without_a_date_uses_the_effective_date():
    portal = FakePortal()

    result = schedule_after_upload(
        portal, deck_id=412, deck_name="D", trunk={"id": 87, "name": "T"},
        effective_date="2026-12-01", ask=None, assign_now=True, now="2026-12-02T00:00:00Z",
    )

    assert result["status"] == assignments.DONE
    assert jobs()[0]["run_at"] == "2026-12-01T00:00:00Z"


def test_empty_confirmation_defaults_to_yes():
    portal = FakePortal()

    result = schedule_after_upload(
        portal, deck_id=412, deck_name="D", trunk={"id": 87, "name": "T"},
        effective_date="2026-12-10", ask=answers("", ""), now="2026-12-04T00:00:00Z",
    )

    assert result["status"] == assignments.PENDING
    assert jobs()[0]["run_at"] == "2026-12-10T00:00:00Z"


def test_immediate_path_assigns_only_its_own_job():
    portal = FakePortal()
    assignments.schedule(deck_id=300, deck_name="older", trunk_id=87, trunk_name="T",
                         run_at="2026-01-01T00:00:00Z")

    result = schedule(portal, date="12/01/2026", now="2026-12-02T00:00:00Z")

    assert result["status"] == assignments.DONE
    assert portal.assigned == [(87, 412)]
    statuses = {row["deck_id"]: row["status"] for row in jobs()}
    assert statuses[300] == assignments.PENDING          # untouched
    assert statuses[412] == assignments.DONE


# --- worker -----------------------------------------------------------------

def test_worker_assigns_a_due_job_and_writes_the_audit():
    portal = FakePortal()
    assignments.schedule(deck_id=412, deck_name="D", trunk_id=87, trunk_name="BTCL TNT TRUNK",
                         run_at="2026-12-01T00:00:00Z")

    results = run_due(portal, now="2026-12-02T00:00:00Z")

    assert results[0]["status"] == assignments.DONE
    assert portal.assigned == [(87, 412)]
    lines = config.ASSIGNMENTS_AUDIT.read_text(encoding="utf-8").splitlines()
    assert json.loads(lines[0])["deck_id"] == 412


def test_worker_ignores_jobs_that_are_not_due_yet():
    portal = FakePortal()
    assignments.schedule(deck_id=412, deck_name="D", trunk_id=87, trunk_name="T",
                         run_at="2026-12-01T00:00:00Z")

    results = run_due(portal, now="2026-11-30T00:00:00Z")

    assert results == []
    assert portal.assigned == []


def test_worker_is_idempotent_when_the_trunk_already_points_at_the_deck():
    portal = FakePortal(trunk={"id": 87, "name": "T", "rate_deck_id": 412})
    assignments.schedule(deck_id=412, deck_name="D", trunk_id=87, trunk_name="T",
                         run_at="2026-12-01T00:00:00Z")

    results = run_due(portal, now="2026-12-02T00:00:00Z")

    assert results[0]["status"] == assignments.DONE
    assert portal.assigned == []


def test_already_assigned_does_not_even_fetch_the_deck():
    """A deck may be deleted while the trunk still points at it; that is already done."""
    portal = FakePortal(trunk={"id": 87, "name": "T", "rate_deck_id": 412})

    def explode(_deck_id):
        raise AssertionError("get_deck must not be called when already assigned")

    portal.get_deck = explode
    assignments.schedule(deck_id=412, deck_name="D", trunk_id=87, trunk_name="T",
                         run_at="2026-12-01T00:00:00Z")

    results = run_due(portal, now="2026-12-02T00:00:00Z")

    assert results[0]["status"] == assignments.DONE


def test_previous_deck_is_captured_at_run_time():
    portal = FakePortal()
    assignments.schedule(deck_id=412, deck_name="D", trunk_id=87, trunk_name="T",
                         run_at="2026-12-01T00:00:00Z", previous_deck_id=203)
    portal.trunk = {"id": 87, "name": "T", "rate_deck_id": 999}

    run_due(portal, now="2026-12-02T00:00:00Z")

    assert jobs()[0]["previous_deck_id"] == 999
    lines = config.ASSIGNMENTS_AUDIT.read_text(encoding="utf-8").splitlines()
    assert json.loads(lines[-1])["previous_deck_id"] == 999


def test_worker_refuses_a_disabled_deck_and_retries():
    portal = FakePortal(deck={"id": 412, "enabled": False, "rate_count": 10})
    assignments.schedule(deck_id=412, deck_name="D", trunk_id=87, trunk_name="T",
                         run_at="2026-12-01T00:00:00Z")

    results = run_due(portal, now="2026-12-02T00:00:00Z")

    assert results[0]["will_retry"] is True
    assert jobs()[0]["status"] == assignments.PENDING
    assert "disabled" in jobs()[0]["last_error"]


def test_worker_refuses_an_empty_deck():
    portal = FakePortal(deck={"id": 412, "enabled": True, "rate_count": 0})
    assignments.schedule(deck_id=412, deck_name="D", trunk_id=87, trunk_name="T",
                         run_at="2026-12-01T00:00:00Z")

    run_due(portal, now="2026-12-02T00:00:00Z")

    assert "no rates" in jobs()[0]["last_error"]


def test_worker_gives_up_after_three_attempts():
    portal = FakePortal(assign_error="portal down")
    assignments.schedule(deck_id=412, deck_name="D", trunk_id=87, trunk_name="T",
                         run_at="2026-12-01T00:00:00Z")

    # Retries back off (1h, then 2h), so advance the clock each time.
    for moment in ("2026-12-02T00:00:00Z", "2026-12-02T01:00:01Z", "2026-12-02T03:00:01Z"):
        run_due(portal, now=moment)

    row = jobs()[0]
    assert row["status"] == assignments.FAILED
    assert row["attempts"] == 3
    assert "portal down" in row["last_error"]


def test_a_failed_job_waits_for_its_backoff_before_retrying():
    portal = FakePortal(assign_error="portal down")
    assignments.schedule(deck_id=412, deck_name="D", trunk_id=87, trunk_name="T",
                         run_at="2026-12-01T00:00:00Z")

    run_due(portal, now="2026-12-02T00:00:00Z")
    assert jobs()[0]["next_attempt_at"] == "2026-12-02T01:00:00Z"

    assert run_due(portal, now="2026-12-02T00:30:00Z") == []     # still backing off
    assert len(run_due(portal, now="2026-12-02T01:00:00Z")) == 1


def test_worker_continues_after_one_job_fails():
    portal = FakePortal(assign_error="boom")
    assignments.schedule(deck_id=412, deck_name="D", trunk_id=87, trunk_name="T",
                         run_at="2026-12-01T00:00:00Z")

    results = run_due(portal, now="2026-12-02T00:00:00Z")

    assert results[0]["status"] == assignments.FAILED


def test_worker_reclaims_stale_running_job():
    portal = FakePortal()
    job_id = assignments.schedule(deck_id=412, deck_name="D", trunk_id=87, trunk_name="T",
                                  run_at="2026-12-01T00:00:00Z")
    conn = assignments.connect()
    try:
        assignments.claim(job_id, "2026-12-01T00:00:00Z", conn=conn)
    finally:
        conn.close()

    results = run_due(portal, now="2026-12-01T01:00:00Z")

    assert len(results) == 1
    assert results[0]["status"] == assignments.DONE
    assert portal.assigned == [(87, 412)]


# --- scheduler detection ----------------------------------------------------

class _Result:
    def __init__(self, code):
        self.returncode = code


def test_scheduler_installed_true(monkeypatch):
    monkeypatch.setattr(scheduling.os, "name", "nt")
    monkeypatch.setattr(scheduling.subprocess, "run", lambda *a, **k: _Result(0))

    assert scheduling.scheduler_installed() is True


def test_scheduler_installed_false(monkeypatch):
    monkeypatch.setattr(scheduling.os, "name", "nt")
    monkeypatch.setattr(scheduling.subprocess, "run", lambda *a, **k: _Result(1))

    assert scheduling.scheduler_installed() is False


def test_scheduler_installed_off_windows(monkeypatch):
    monkeypatch.setattr(scheduling.os, "name", "posix")

    assert scheduling.scheduler_installed() is None


def test_scheduler_installed_tolerates_errors(monkeypatch):
    monkeypatch.setattr(scheduling.os, "name", "nt")

    def boom(*_args, **_kwargs):
        raise OSError("no schtasks")

    monkeypatch.setattr(scheduling.subprocess, "run", boom)

    assert scheduling.scheduler_installed() is None
