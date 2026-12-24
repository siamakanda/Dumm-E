"""Pure scheduling helpers used by the Activate route handlers."""
import datetime as dt
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

from webapp.schedule_plan import plan_immediate_activation, plan_scheduled_activation

NOW = dt.datetime(2026, 12, 24, 12, 0, tzinfo=dt.timezone.utc)
JOB = {"id": 4, "requested_deck_name": None, "effective_date": "2026-12-25"}
TRUNK = {"id": 9, "name": "BTCL TNT TRUNK"}


def test_scheduled_activation_accepts_future_time_and_builds_payload():
    plan = plan_scheduled_activation(
        JOB, TRUNK, activate_date="2026-12-25", activate_time="03:05",
        replace_existing="on", now_moment=NOW)
    assert plan["errors"] == []
    assert plan["run_at"] == "2026-12-25T03:05:00Z"
    assert plan["deck_name"] == "BTCL TNT 12/25/2026"
    assert plan["replace"] is True
    assert plan["values"]["replace_existing"] is True


def test_scheduled_activation_rejects_bad_date_and_too_soon():
    bad = plan_scheduled_activation(
        JOB, TRUNK, activate_date="nope", activate_time="10:00",
        replace_existing="", now_moment=NOW)
    assert any("valid date" in error for error in bad["errors"])
    assert bad["run_at"] is None
    soon = plan_scheduled_activation(
        JOB, TRUNK, activate_date="2026-12-24", activate_time="12:01",
        replace_existing="", now_moment=NOW)
    assert any("at least 2 minutes" in error for error in soon["errors"])
    assert soon["run_at"] is None


def test_scheduled_activation_prefers_requested_deck_name():
    job = {"requested_deck_name": "Custom Name", "effective_date": "2026-12-25"}
    plan = plan_scheduled_activation(
        job, TRUNK, activate_date="2026-12-25", activate_time="03:05",
        replace_existing="false", now_moment=NOW)
    assert plan["deck_name"] == "Custom Name"
    assert plan["replace"] is False


def test_immediate_activation_uses_now_and_truthy_replace():
    plan = plan_immediate_activation(
        JOB, TRUNK, replace_existing="yes", now_moment=NOW)
    assert plan["run_at"] == "2026-12-24T12:00:00Z"
    assert plan["replace"] is True
    assert plan["deck_name"] == "BTCL TNT 12/25/2026"
