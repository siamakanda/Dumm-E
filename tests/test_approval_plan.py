"""Pure approval planning: warning/delta acknowledgements and activation choices."""
import datetime as dt
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import assignments
import jobs
from webapp.approval_plan import plan_approval

NOW = dt.datetime(2026, 12, 24, 12, 0, tzinfo=dt.timezone.utc)


def _job(**overrides):
    job = {"id": 1, "status": "ready_for_review", "trunk_id": 10,
           "effective_date": "2026-12-24", "approved_at": None,
           "billing_cycle_confirmed": 1, "converted_row_count": 10}
    job["processed_inputs_hash"] = jobs.inputs_hash(job, [])
    job.update(overrides)
    return job


def _plan(form=None, *, job=None, findings=None, diff_summary=None, activation="later",
          date_text="", time_text="", replace="", busy=None, now=NOW):
    if diff_summary is None:
        diff_summary = {"counts": {"prefix_count": 1000, "active_prefix_count": 1000}}
    return plan_approval(
        job or _job(), findings or [], diff_summary,
        trunk={"id": 10, "name": "T", "carrier_id": 5}, diff_progress=None, files=[],
        form=form or {}, activation=activation, activate_date=date_text,
        activate_time=time_text, replace_existing=replace,
        trunk_assignments=busy or [], now_moment=now)


def test_later_mode_needs_no_acknowledgements_unless_warnings_exist():
    plain = _plan()
    assert plain["errors"] == []
    assert plain["activation_mode"] == "later"
    assert plain["planned_run_at"] is None

    warning = {"id": 7, "severity": "warn"}
    blocked = _plan(findings=[warning])
    assert any("Acknowledge all 1 warning" in item for item in blocked["errors"])
    allowed = _plan({"ack_7": "on"}, findings=[warning])
    assert allowed["errors"] == [] and allowed["acknowledged"] == [7]


def test_delta_warning_requires_explicit_acknowledgement():
    summary = {"counts": {"prefix_count": 5, "active_prefix_count": 100}}
    blocked = _plan(diff_summary=summary)
    assert any("low-coverage warning" in item for item in blocked["errors"])
    allowed = _plan({"ack_delta_full": "1"}, diff_summary=summary)
    assert allowed["errors"] == [] and allowed["delta_warning"] is True


def test_scheduled_mode_validates_future_time_and_persists_utc_run_at():
    past = _plan(activation="scheduled", date_text="2026-12-24",
                 time_text="11:00")
    assert any("at least 2 minutes in the future" in item for item in past["errors"])
    bad = _plan(activation="scheduled", date_text="not-a-date", time_text="10:00")
    assert any("valid date" in item for item in bad["errors"])
    good = _plan(activation="scheduled", date_text="2026-12-25", time_text="03:30")
    assert good["errors"] == []
    assert good["activation_mode"] == "scheduled"
    assert good["planned_run_at"] == "2026-12-25T03:30:00Z"


def test_immediate_mode_is_blocked_by_any_busy_assignment_on_the_trunk():
    busy = [{"status": assignments.RUNNING, "deck_name": "Other", "run_at": "2026-12-24T12:05:00Z"}]
    plan = _plan(activation="immediate", busy=busy)
    assert any("Cannot activate immediately" in item for item in plan["errors"])


def test_scheduled_mode_distinguishes_running_from_pending_and_replace():
    running = [{"status": assignments.RUNNING, "deck_name": "Running", "run_at": "x"}]
    assert any("already running" in item for item in _plan(
        activation="scheduled", date_text="2026-12-25", time_text="01:00",
        replace="1", busy=running)["errors"])

    pending = [{"status": assignments.PENDING, "deck_name": "Queued",
                "run_at": "2026-12-25T02:00:00Z"}]
    blocked = _plan(activation="scheduled", date_text="2026-12-25", time_text="01:00",
                    busy=pending)
    assert any("Replace existing" in item for item in blocked["errors"])
    assert blocked["planned_run_at"] is None
    replaced = _plan(activation="scheduled", date_text="2026-12-25", time_text="01:00",
                     replace="yes", busy=pending)
    assert replaced["errors"] == [] and replaced["replace"] is True
    assert replaced["planned_run_at"] == "2026-12-25T01:00:00Z"


def test_unknown_mode_is_rejected_instead_of_silently_scheduling():
    plan = _plan(activation="tomorrow")
    assert plan["activation_mode"] == "later"
    assert any("Choose when the deck should activate" in item for item in plan["errors"])
