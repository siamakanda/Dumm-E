"""Pure discard/delete route pre-checks."""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

from webapp.discard_plan import plan_discard


def _plan(job, **overrides):
    values = {"existing_discard": False, "progress": None, "diff_progress": None,
              "active_commands": [], "confirm_discard": ""}
    values.update(overrides)
    return plan_discard(job, **values)


def test_active_or_non_deletable_task_is_rejected():
    plan = _plan({"status": "active"})
    assert plan["http_error"][0] == 409
    assert "cannot be deleted" in plan["http_error"][1]
    assert plan["action"] is None


def test_delete_requires_confirmation_and_uses_delete_wording():
    job = {"status": "failed"}
    unconfirmed = _plan(job, confirm_discard="")
    assert unconfirmed["render_errors"] == [
        "Tick the confirmation box to delete this task."]
    confirmed = _plan(job, confirm_discard="yes")
    assert confirmed["action"] == "delete" and confirmed["render_errors"] == []


def test_discard_requires_confirmation_and_uses_discard_wording():
    job = {"status": "uploaded"}
    unconfirmed = _plan(job, confirm_discard="0")
    assert unconfirmed["render_errors"] == [
        "Tick the confirmation box to discard this task."]
    confirmed = _plan(job, confirm_discard="on")
    assert confirmed["action"] == "discard" and confirmed["is_discard"] is True


def test_existing_pending_discard_redirects_only_when_confirmed():
    job = {"status": "uploaded"}
    unconfirmed = _plan(job, existing_discard=True, confirm_discard="")
    assert unconfirmed["render_errors"] == [
        "Tick the confirmation box to discard this task."]
    redirect = _plan(job, existing_discard=True, confirm_discard="true")
    assert redirect["action"] == "already_requested" and redirect["http_error"] is None


def test_queued_or_running_work_blocks_delete():
    job = {"status": "ready_for_review"}
    for overrides in (
        {"progress": {"state": "queued"}},
        {"diff_progress": {"state": "running"}},
        {"active_commands": [{"id": 1}]},
    ):
        plan = _plan(job, confirm_discard="yes", **overrides)
        assert plan["http_error"][0] == 409
        assert "work queued or running" in plan["http_error"][1]
