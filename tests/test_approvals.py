"""Approval rules shared by the Review page and the POST approve handler."""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import approvals
import config

TRUNK = {"id": 87, "name": "BTCL TNT TRUNK"}
CLEAN_JOB = {
    "id": 1,
    "trunk_id": 87,
    "effective_date": "2027-01-01",
    "billing_cycle": "12/6",
    "billing_cycle_confirmed": 1,
    "converted_row_count": 2,
}
GOOD_SUMMARY = {"counts": {"prefix_count": 10, "active_prefix_count": 10}}


def test_delta_full_warning_triggers_only_below_the_coverage_threshold(monkeypatch):
    monkeypatch.setattr(config, "PREFIX_COUNT_FULL_WARN", 0.7)

    below = approvals.delta_full_warning(
        {"counts": {"prefix_count": 6, "active_prefix_count": 10}})
    at = approvals.delta_full_warning(
        {"counts": {"prefix_count": 7, "active_prefix_count": 10}})

    assert below is not None and below["ratio"] == 0.6
    assert at is None


def test_delta_full_warning_ignores_missing_and_unavailable_summaries():
    assert approvals.delta_full_warning(None) is None
    assert approvals.delta_full_warning(
        {"counts": {"unavailable": True, "prefix_count": 1, "active_prefix_count": 10}}) is None
    assert approvals.delta_full_warning(
        {"counts": {"prefix_count": 1, "active_prefix_count": 0}}) is None


def test_deck_name_for_builds_the_trunk_date_name():
    assert approvals.deck_name_for({"effective_date": "2027-01-01"},
                                   TRUNK) == "BTCL TNT 01/01/2027"
    assert approvals.deck_name_for({"effective_date": None}, TRUNK) is None
    assert approvals.deck_name_for({"effective_date": "2027-01-01"}, None) is None


def test_checklist_is_empty_for_a_clean_confirmed_job():
    assert approvals.checklist(CLEAN_JOB, [], GOOD_SUMMARY, trunk=TRUNK) == []


def test_checklist_reports_every_blocker_in_order():
    findings = [{"severity": "error"}, {"severity": "warn"}]
    job = {**CLEAN_JOB, "billing_cycle_confirmed": 0, "converted_row_count": 0,
           "effective_date": None}

    blockers = approvals.checklist(job, findings, None, trunk=None, reprocess_needed=True)

    assert len(blockers) == 6
    assert "Reprocess deck" in blockers[0]
    assert "validation errors" in blockers[1]
    assert "Rate comparison against the current deck is unavailable" in blockers[2]
    assert "billing cycle" in blockers[3]
    assert "valid trunk" in blockers[4]
    assert "no converted deck" in blockers[5]


def test_checklist_shows_diff_progress_while_the_diff_is_computing():
    blockers = approvals.checklist(
        CLEAN_JOB, [], {"counts": {"unavailable": True}}, trunk=TRUNK,
        diff_progress={"state": "running"})

    assert blockers == [
        "Rate comparison is still computing - approval will unlock when it finishes."]


def test_checklist_treats_missing_summary_before_diff_progress_as_computing():
    job = {**CLEAN_JOB, "status": "ready_for_review"}

    blockers = approvals.checklist(job, [], None, trunk=TRUNK, diff_progress=None)

    assert blockers == [
        "Rate comparison is still computing - approval will unlock when it finishes."]

    failed = approvals.checklist(
        job, [], None, trunk=TRUNK, diff_progress={"state": "failed"})
    assert "unavailable" in failed[0]


def test_checklist_requires_an_effective_date_when_a_trunk_is_chosen():
    job = {**CLEAN_JOB, "effective_date": None}

    blockers = approvals.checklist(job, [], GOOD_SUMMARY, trunk=TRUNK)

    assert blockers == ["Set an effective date on the Understood tab."]
