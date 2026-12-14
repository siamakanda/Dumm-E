"""Rolling a completed assignment back to the deck the trunk had before it."""
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import assignments
import config
import worker


class FakePortal:
    """Answers trunk reads and records every assignment it is asked to make."""

    def __init__(self, current_deck=None, fail=False):
        self.trunk = {"id": 87, "name": "BTCL TNT TRUNK", "rate_deck_id": current_deck}
        self.assigned = []
        self.fail = fail

    def get_trunk(self, trunk_id):
        if self.fail:
            raise RuntimeError("portal is down")
        return dict(self.trunk)

    def assign_rate_deck(self, trunk_id, deck_id):
        self.assigned.append((trunk_id, deck_id))
        self.trunk["rate_deck_id"] = deck_id
        return {"id": trunk_id, "rate_deck_id": deck_id}


def _done_job(previous, *, captured=True, deck_id=199):
    """A job that already ran: the trunk was moved to ``deck_id`` and the prior one recorded."""
    job_id = assignments.schedule(deck_id=deck_id, deck_name="D", trunk_id=87,
                                  trunk_name="BTCL TNT TRUNK",
                                  run_at="2026-12-01T00:00:00Z")
    conn = assignments.connect()
    try:
        assignments.set_previous_deck(job_id, previous, conn=conn)
        assignments.claim(job_id, "2026-12-01T00:00:00Z", conn=conn)
        assignments.finish(job_id, assignments.DONE, conn=conn)
        if not captured:
            conn.execute("UPDATE assignments SET previous_captured=0 WHERE id=?", (job_id,))
            conn.commit()
    finally:
        conn.close()
    return job_id


# --- the happy path --------------------------------------------------------

def test_rollback_restores_the_previous_deck():
    job_id = _done_job(previous=150)
    portal = FakePortal(current_deck=199)

    result = worker.rollback_job(portal, job_id)

    assert result["rolled_back"] is True
    assert result["restored_deck_id"] == 150
    assert portal.assigned == [(87, 150)]


def test_rollback_clears_a_trunk_that_had_no_deck():
    """``None`` is a real prior state: the trunk was unassigned, so it must be again."""
    job_id = _done_job(previous=None)
    portal = FakePortal(current_deck=199)

    result = worker.rollback_job(portal, job_id)

    assert result["rolled_back"] is True
    assert portal.assigned == [(87, None)]


def test_rollback_is_stamped_so_it_cannot_run_twice():
    job_id = _done_job(previous=150)

    worker.rollback_job(FakePortal(current_deck=199), job_id)
    second = worker.rollback_job(FakePortal(current_deck=150), job_id)

    assert second["rolled_back"] is False
    assert "already rolled back" in second["error"]


def test_rollback_is_audited():
    job_id = _done_job(previous=150)
    before = len(_audit_lines())

    worker.rollback_job(FakePortal(current_deck=199), job_id)

    assert len(_audit_lines()) == before + 1
    assert '"status": "rolled_back"' in _audit_lines()[-1]


# --- the refusals ----------------------------------------------------------

def test_a_pending_job_cannot_be_rolled_back():
    """Nothing was assigned yet, so there is nothing to put back."""
    job_id = assignments.schedule(deck_id=199, deck_name="D", trunk_id=87, trunk_name="T",
                                  run_at="2026-12-01T00:00:00Z")
    portal = FakePortal(current_deck=150)

    result = worker.rollback_job(portal, job_id)

    assert result["rolled_back"] is False
    assert portal.assigned == []
    assert "only a completed job" in result["error"]


def test_a_never_captured_job_refuses_rather_than_guessing():
    """An old row with no recorded prior deck must not be treated as 'had no deck'."""
    job_id = _done_job(previous=None, captured=False)
    portal = FakePortal(current_deck=199)

    result = worker.rollback_job(portal, job_id)

    assert result["rolled_back"] is False
    assert portal.assigned == []
    assert "never recorded" in result["error"]


def test_rollback_refuses_when_the_trunk_was_repointed_since():
    """Someone else changed the trunk; overwriting that with our history would be wrong."""
    job_id = _done_job(previous=150)
    portal = FakePortal(current_deck=250)

    result = worker.rollback_job(portal, job_id)

    assert result["rolled_back"] is False
    assert portal.assigned == []
    assert "re-pointed" in result["error"]


def test_rollback_refuses_when_the_trunk_was_cleared():
    """Clearing the deck is a deliberate change too; restoring old history would undo it."""
    job_id = _done_job(previous=150)
    portal = FakePortal(current_deck=None)

    result = worker.rollback_job(portal, job_id)

    assert result["rolled_back"] is False
    assert portal.assigned == []
    assert "re-pointed" in result["error"]


def test_rollback_reports_a_portal_failure_without_raising():
    job_id = _done_job(previous=150)

    result = worker.rollback_job(FakePortal(fail=True), job_id)

    assert result["rolled_back"] is False
    assert "portal is down" in result["error"]


def test_rollback_of_a_missing_job_refuses():
    result = worker.rollback_job(FakePortal(), 9999)

    assert result["rolled_back"] is False
    assert "not found" in result["error"]


# --- helpers ---------------------------------------------------------------

def _audit_lines():
    path = pathlib.Path(config.ASSIGNMENTS_AUDIT)
    if not path.is_file():
        return []
    return path.read_text(encoding="utf-8").splitlines()


@pytest.mark.parametrize("previous,expected", [(150, "deck #150"), (None, "no deck")])
def test_report_names_what_was_restored(capsys, previous, expected):
    result = {"job_id": 1, "trunk_name": "T", "restored_deck_id": previous,
              "rolled_back": True}

    worker.report_rollback(result)

    assert expected in capsys.readouterr().out


class StalePortal(FakePortal):
    """Accepts the PATCH but leaves the trunk where it was - the rollback did not land."""

    def assign_rate_deck(self, trunk_id, deck_id):
        self.assigned.append((trunk_id, deck_id))
        return {"id": trunk_id, "rate_deck_id": deck_id}


def test_rollback_is_refused_when_the_trunk_does_not_move():
    job_id = _done_job(previous=150)
    portal = StalePortal(current_deck=199)

    result = worker.rollback_job(portal, job_id)

    assert result["rolled_back"] is False
    assert "readback mismatch" in result["error"]
    assert assignments.get(job_id)["rolled_back_at"] is None      # not stamped: retry is possible
