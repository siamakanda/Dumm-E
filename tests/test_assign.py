"""Scheduling and the due-assignment worker (the portal is faked, no network)."""
import json
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import assignments
from scheduling import schedule_after_upload
from worker import _run_one, report_results, run_due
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


def test_date_and_time_default_to_the_effective_date_and_now():
    portal = FakePortal()

    schedule_after_upload(
        portal, deck_id=412, deck_name="D", trunk={"id": 87, "name": "T"},
        effective_date="2026-12-01", ask=answers("y", "", ""), now="2026-11-30T00:00:00Z",
    )

    # Both prompts are pre-filled; empty replies keep the defaults. The date comes from the
    # deck's effective date, the time from the clock - stored as the matching UTC instant.
    row = jobs()[0]
    assert row["run_at"].startswith("2026-12-01") or row["run_at"].startswith("2026-11-30")
    assert row["run_at"].endswith("Z")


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


def test_assign_now_uses_the_current_instant():
    """'Assign now' must mean now, not midnight of the deck's effective date."""
    portal = FakePortal()

    result = schedule_after_upload(
        portal, deck_id=412, deck_name="D", trunk={"id": 87, "name": "T"},
        effective_date="2026-12-01", ask=None, assign_now=True, now="2026-12-02T00:00:00Z",
    )

    assert result["status"] == assignments.DONE
    assert jobs()[0]["run_at"] == "2026-12-02T00:00:00Z"


def test_assign_now_with_a_future_effective_date_still_assigns_immediately():
    """A deck effective in a week must not turn --assign-now into a future queue entry."""
    portal = FakePortal()

    result = schedule_after_upload(
        portal, deck_id=412, deck_name="D", trunk={"id": 87, "name": "T"},
        effective_date="2026-12-20", ask=None, assign_now=True, now="2026-12-02T00:00:00Z",
    )

    assert result["status"] == assignments.DONE
    assert jobs()[0]["run_at"] == "2026-12-02T00:00:00Z"


def test_a_reclaimed_job_is_not_patched_by_the_stale_worker():
    """A slow worker waking after a reclaim must not PATCH over the newer attempt."""
    portal = FakePortal()
    job_id = assignments.schedule(deck_id=412, deck_name="D", trunk_id=87,
                                  trunk_name="T", run_at="2026-01-01T00:00:00Z")
    conn = assignments.connect()
    try:
        stale = assignments.get(job_id, conn=conn)          # attempts 0
        assert assignments.claim(job_id, "2026-01-01T00:00:00Z", conn=conn,
                                 trunk_id=87)
        conn.execute("UPDATE assignments SET status=? WHERE id=?",
                     (assignments.PENDING, job_id))
        conn.commit()
        assert assignments.claim(job_id, "2026-01-01T00:01:00Z", conn=conn,
                                 trunk_id=87)
        result = _run_one(portal, stale, conn, "2026-01-01T00:02:00Z")
    finally:
        conn.close()

    assert result["status"] == assignments.FAILED
    assert "reclaimed" in result["error"]
    assert portal.assigned == []


def test_an_immediate_assignment_waits_when_the_trunk_is_busy():
    portal = FakePortal()
    busy = assignments.schedule(deck_id=300, deck_name="busy", trunk_id=87,
                                trunk_name="T", run_at="2026-01-01T00:00:00Z")
    conn = assignments.connect()
    try:
        assert assignments.claim(busy, "2026-01-01T00:00:00Z", conn=conn, trunk_id=87)
    finally:
        conn.close()

    result = schedule(portal, date="12/01/2026", now="2026-12-02T00:00:00Z")

    assert result["status"] == assignments.PENDING
    assert "another assignment" in result["note"]
    assert portal.assigned == []


def test_the_same_deck_cannot_be_queued_twice_on_one_trunk():
    """Deck 243 was queued twice 30 minutes apart; a second active job is now refused."""
    portal = FakePortal()
    schedule(portal, date="12/01/2026", now="2026-11-30T00:00:00Z")

    with pytest.raises(ValueError, match="already queued"):
        schedule(portal, date="12/02/2026", now="2026-11-30T00:00:00Z")


def test_the_install_hint_names_install_sh_on_systemd(monkeypatch, capsys):
    monkeypatch.setattr("scheduling.scheduler.installed", lambda: False)
    monkeypatch.setattr("scheduling.scheduler.backend", lambda: "systemd")
    monkeypatch.setattr("scheduling.scheduler.configured_interval", lambda: 60)

    schedule(FakePortal(), now="2026-11-30T00:00:00Z")

    assert "install.sh" in capsys.readouterr().out


def test_empty_confirmation_defaults_to_yes():
    portal = FakePortal()

    result = schedule_after_upload(
        portal, deck_id=412, deck_name="D", trunk={"id": 87, "name": "T"},
        effective_date="2026-12-10", ask=answers("", "", ""), now="2026-12-04T00:00:00Z",
    )

    assert result["status"] == assignments.PENDING
    assert jobs()[0]["run_at"].endswith("Z")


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


# --- reload_pushed on assignment ------------------------------------------
#
# A trunk PATCH can succeed while the switch reports it did not push a reload, meaning the trunk
# still serves the old deck. The assignment is done either way, but the warning must appear.

class ReloadPortal(FakePortal):
    def __init__(self, reload_pushed, **kwargs):
        super().__init__(**kwargs)
        self.reload_pushed = reload_pushed

    def assign_rate_deck(self, trunk_id, deck_id, *, inbound=False, trunk=None):
        self.assigned.append((trunk_id, deck_id))
        self.trunk = {**self.trunk, "rate_deck_id": deck_id}
        return {"id": trunk_id, "rate_deck_id": deck_id,
                "reload_pushed": self.reload_pushed}


def run_due_with(portal, now="2026-12-02T00:00:00Z"):
    """Process the queue the way the worker does: run, then report each result.

    ``run_due`` only returns results; ``report_results`` is what prints them, so a test about
    printed warnings has to go through both.
    """
    assignments.schedule(deck_id=412, deck_name="D", trunk_id=87, trunk_name="T",
                         run_at="2026-12-01T00:00:00Z")
    results = run_due(portal, now=now)
    report_results(results)
    return results


def test_an_assignment_without_a_reload_warns(capsys):
    results = run_due_with(ReloadPortal(reload_pushed=False))

    assert results[0]["status"] == assignments.DONE
    assert "did not push a reload" in capsys.readouterr().out


def test_a_pushed_reload_is_silent_on_assignment(capsys):
    run_due_with(ReloadPortal(reload_pushed=True))

    assert "did not push a reload" not in capsys.readouterr().out


def test_the_result_records_what_the_switch_reported():
    results = run_due_with(ReloadPortal(reload_pushed=False))

    assert results[0]["reload_pushed"] is False


def test_the_audit_keeps_the_response_with_its_reload_flag():
    run_due_with(ReloadPortal(reload_pushed=False))

    lines = pathlib.Path(config.ASSIGNMENTS_AUDIT).read_text(encoding="utf-8").splitlines()
    record = json.loads(lines[-1])
    assert record["response"]["reload_pushed"] is False


class StalePortal(FakePortal):
    """Accepts the PATCH but never actually moves the trunk - a silent no-op on the switch."""

    def assign_rate_deck(self, trunk_id, deck_id, *, inbound=False, trunk=None):
        self.assigned.append((trunk_id, deck_id))
        return {"id": trunk_id, "rate_deck_id": deck_id}


def test_a_silent_noop_assignment_fails_the_readback():
    """A 200 from the PATCH is not proof; the trunk is read back and must point at the deck."""
    results = run_due_with(StalePortal())

    assert results[0]["status"] == assignments.FAILED
    assert "readback mismatch" in results[0]["error"]
    assert results[0]["will_retry"] is True


def test_a_real_assignment_passes_the_readback():
    results = run_due_with(FakePortal())

    assert results[0]["status"] == assignments.DONE
