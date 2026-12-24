"""Pure upload-form planning: required fields, filename date hints and validation."""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

from webapp.upload_plan import plan_upload_submission


def _plan(**overrides):
    values = {
        "has_trunk": True, "selected_names": ["ANI_10_28_2026_rates.csv"],
        "pending_files": None, "token": "", "trunk_id": "7",
        "effective_date": "", "effective_date_source": "",
        "billing_cycle": "12/6", "merge_files": "", "confirm_duplicate": "",
    }
    values.update(overrides)
    return plan_upload_submission(**values)


def test_filename_hint_fills_missing_effective_date():
    plan = _plan()
    assert plan["errors"] == []
    assert plan["date_text"] == "2026-10-28"
    assert plan["date_source"] == "filename_hint"
    assert plan["form_values"]["effective_date_source"] == "filename_hint"
    assert plan["confirmed"] == 1


def test_missing_trunk_files_and_expired_token_are_reported():
    empty = _plan(has_trunk=False, selected_names=[], pending_files=None)
    assert "Choose a trunk from the list." in empty["errors"]
    assert "Choose at least one CSV, XLSX or ZIP file." in empty["errors"]
    expired = _plan(selected_names=[], pending_files=None, token="abc")
    assert any("confirmation expired" in item for item in expired["errors"])


def test_pending_files_are_used_for_date_hint_when_no_new_files():
    plan = _plan(selected_names=[], pending_files=["rates 2026-11-14.csv"], token="tok")
    assert plan["errors"] == []
    assert plan["date_text"] == "2026-11-14"
    assert plan["date_source"] == "filename_hint"


def test_explicit_date_and_bad_date_and_bad_cycle():
    explicit = _plan(effective_date="2026-12-25", effective_date_source="operator")
    assert explicit["date_value"] == "2026-12-25"
    assert explicit["date_source"] == "operator"
    bad = _plan(effective_date="not-a-date", billing_cycle="oops")
    assert any("effective date" in item for item in bad["errors"])
    assert any("billing cycle" in item for item in bad["errors"])


def test_flags_and_confirmed_duplicate_are_parsed():
    plan = _plan(selected_names=["rates.csv"], merge_files="on", confirm_duplicate="yes")
    assert plan["merge_flag"] is True
    assert plan["confirmed_dup"] is True
    assert plan["form_values"]["merge_files"] is True
    assert plan["form_values"]["trunk_id"] == "7"
