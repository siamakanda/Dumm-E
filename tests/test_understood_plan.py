"""Pure Understood-form validation and extracted-field merging."""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

from webapp.understood_plan import merge_extracted_fields, parse_understood_submission

JOB = {"trunk_id": 3, "effective_date": "2026-12-01", "billing_cycle": "12/6"}
TRUNK = {"id": 9, "name": "BTCL TNT TRUNK", "carrier_name": "BTCL"}


def _parse(trunk=TRUNK, **overrides):
    values = {"trunk_id": "9", "effective_date": "2026-12-25",
              "billing_cycle": "6/6", "confirm_billing_cycle": "on",
              "merge_files": ""}
    values.update(overrides)
    return parse_understood_submission(JOB, trunk, **values)


def test_valid_submission_normalizes_values():
    result = _parse()
    assert result["errors"] == []
    assert result["new_trunk_id"] == 9
    assert result["date_value"] == "2026-12-25"
    assert result["cycle_value"] == "6/6"
    assert result["confirmed"] == 1 and result["merge_flag"] == 0


def test_missing_trunk_and_bad_date_cycle_are_reported_but_old_values_kept():
    result = _parse(trunk=None, trunk_id="x", effective_date="nope",
                    billing_cycle="bad")
    assert "Choose a trunk from the list." in result["errors"]
    assert any("effective date" in item for item in result["errors"])
    assert any("billing cycle" in item for item in result["errors"])
    assert result["new_trunk_id"] == 3
    assert result["date_value"] == "2026-12-01"
    assert result["cycle_value"] == "12/6"


def test_blank_date_clears_value_and_flags_merge():
    result = _parse(effective_date="", merge_files="yes")
    assert result["errors"] == []
    assert result["date_value"] is None
    assert result["merge_flag"] == 1


def test_merge_extracted_replaces_existing_fields_and_adds_missing():
    records = [{"field": "carrier", "value": "old"},
               {"field": "trunk", "value": "old"}]
    merged = merge_extracted_fields(
        records, trunk_name="BTCL TNT TRUNK", carrier_name="BTCL",
        date_value="2026-12-25", cycle_value="6/6", cycle_text="6/6")
    by_field = {item["field"]: item for item in merged}
    assert by_field["trunk"]["value"] == "BTCL TNT TRUNK"
    assert by_field["carrier"]["value"] == "BTCL"
    assert by_field["effective_date"]["source"] == "operator"
    assert by_field["billing_cycle"]["value"] == "6/6"


def test_merge_extracted_starts_from_trunk_defaults_when_empty():
    merged = merge_extracted_fields(
        [], trunk_name="T", carrier_name=None, date_value=None, cycle_value=None,
        cycle_text="")
    by_field = {item["field"]: item for item in merged}
    assert by_field["carrier"]["source"] == "trunk_default"
    assert by_field["trunk"]["value"] == "T"
    assert by_field["effective_date"]["source"] == "missing"
    assert by_field["billing_cycle"]["confidence"] == 0.0
