"""Background job processing: convert, validate, findings, understood fields."""
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import directory
import job_runner
import jobs


class _Portal:
    def list_carriers(self):
        return [{"id": 59, "name": "BTCL Test Carrier"}]

    def list_trunks(self):
        return [{"id": 87, "carrier_id": 59, "name": "BTCL TNT TRUNK",
                 "rate_deck_id": 203}]


GOOD_CSV = (
    "Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur,Effective Date\n"
    "1201200,0.0070,0.0070,12,6,2027-01-01\n"
    "1201201,0.0020,0.0030,12,6,2027-01-01\n"
)


def _seed_trunk():
    directory.sync_trunks(_Portal(), now="2026-12-15T10:00:00Z")


def _make_job(tmp_path, files):
    _seed_trunk()
    job_id = jobs.create_job(trunk_id=87)
    for name, text in files:
        path = tmp_path / name
        path.write_text(text, encoding="utf-8")
        jobs.add_file(job_id, role="original", path=str(path), sha256=name * 8,
                      size_bytes=len(text.encode()), original_name=name)
    return job_id


def _extracted(job_id):
    return {rec["field"]: rec for rec in json.loads(jobs.get_job(job_id)["extracted_json"])}


def test_valid_job_becomes_ready_for_review_with_understood_fields(tmp_path):
    job_id = _make_job(tmp_path, [("deck.csv", GOOD_CSV)])

    status = job_runner.process_job(job_id)

    assert status == "ready_for_review"
    job = jobs.get_job(job_id)
    assert job["status"] == "ready_for_review"
    assert job["effective_date"] == "2027-01-01"
    assert job["billing_cycle"] == "12/6"
    assert job["converted_row_count"] == 2
    files = jobs.list_files(job_id)
    converted = [f for f in files if f["role"] == "converted"]
    assert len(converted) == 1
    assert pathlib.Path(converted[0]["path"]).is_file()
    # exact rate text preserved in the converted CSV (no float round-trip)
    assert "0.0070" in pathlib.Path(converted[0]["path"]).read_text(encoding="utf-8")
    extracted = _extracted(job_id)
    assert extracted["carrier"]["value"] == "BTCL Test Carrier"
    assert extracted["trunk"]["value"] == "BTCL TNT TRUNK"
    assert extracted["effective_date"] == {
        "field": "effective_date", "value": "2027-01-01", "source": "csv",
        "confidence": 1.0}
    assert extracted["billing_cycle"]["source"] == "csv"
    assert any(e["action"] == "processed" for e in jobs.events_for(job_id))


def test_missing_billing_columns_fall_back_to_default_and_warn_on_date(tmp_path):
    text = ("Prefix,Inter Rate,Intra Rate\n"
            "1201200,0.001,0.001\n")
    job_id = _make_job(tmp_path, [("bare.csv", text)])

    status = job_runner.process_job(job_id)

    assert status == "ready_for_review"
    job = jobs.get_job(job_id)
    assert job["billing_cycle"] == "12/6"
    assert job["billing_cycle_confirmed"] == 0
    assert job["effective_date"] is None
    findings = jobs.list_findings(job_id)
    assert any(f["code"] == "missing_effective_date" for f in findings)
    assert _extracted(job_id)["billing_cycle"]["source"] == "default"


def test_unknown_layout_becomes_needs_input(tmp_path):
    job_id = _make_job(tmp_path, [("weird.csv", "Foo,Bar\n1,2\n")])

    status = job_runner.process_job(job_id)

    assert status == "needs_input"
    job = jobs.get_job(job_id)
    assert job["status"] == "needs_input"
    assert "cannot find" in job["failure_reason"]
    assert not [f for f in jobs.list_files(job_id) if f["role"] == "converted"]


def test_duplicate_prefixes_are_stored_as_an_error_finding(tmp_path):
    text = ("Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur,Effective Date\n"
            "1201200,0.001,0.001,12,6,2027-01-01\n"
            "1201200,0.002,0.002,12,6,2027-01-01\n")
    job_id = _make_job(tmp_path, [("dup.csv", text)])

    status = job_runner.process_job(job_id)

    assert status == "ready_for_review"
    findings = jobs.list_findings(job_id)
    error = next(f for f in findings if f["code"] == "duplicate_prefix")
    assert error["severity"] == "error"
    assert error["rows"] == [0, 1]
    assert error["file_id"]


def test_several_dates_stop_and_ask(tmp_path):
    text = ("Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur,Effective Date\n"
            "1201200,0.001,0.001,12,6,2027-01-01\n"
            "1201201,0.001,0.001,12,6,2027-02-01\n")
    job_id = _make_job(tmp_path, [("dates.csv", text)])

    status = job_runner.process_job(job_id)

    assert status == "needs_input"
    assert "several effective dates" in jobs.get_job(job_id)["failure_reason"]


def test_multiple_files_convert_separately(tmp_path):
    job_id = _make_job(tmp_path, [("a.csv", GOOD_CSV), ("b.csv", GOOD_CSV)])

    status = job_runner.process_job(job_id)

    assert status == "ready_for_review"
    converted = [f for f in jobs.list_files(job_id) if f["role"] == "converted"]
    assert len(converted) == 2
    assert jobs.get_job(job_id)["converted_row_count"] == 4


def test_reprocessing_replaces_converted_files_and_findings(tmp_path):
    job_id = _make_job(tmp_path, [("dup.csv",
                                  "Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur,Effective Date\n"
                                  "1201200,0.001,0.001,12,6,2027-01-01\n"
                                  "1201200,0.002,0.002,12,6,2027-01-01\n")])
    job_runner.process_job(job_id)
    first_path = [f for f in jobs.list_files(job_id)
                  if f["role"] == "converted"][0]["path"]

    jobs.update_job_fields(job_id, effective_date="2027-03-03")
    jobs.transition(job_id, "received", action="understood_saved")
    status = job_runner.process_job(job_id)

    assert status == "ready_for_review"
    converted = [f for f in jobs.list_files(job_id) if f["role"] == "converted"]
    assert len(converted) == 1
    findings = jobs.list_findings(job_id)
    assert len([f for f in findings if f["code"] == "duplicate_prefix"]) == 1
    assert jobs.get_job(job_id)["effective_date"] == "2027-03-03"
    assert first_path == converted[0]["path"] or pathlib.Path(converted[0]["path"]).is_file()


def test_missing_source_file_becomes_needs_input(tmp_path):
    job_id = _make_job(tmp_path, [("gone.csv", GOOD_CSV)])
    pathlib.Path(jobs.list_files(job_id)[0]["path"]).unlink()

    assert job_runner.process_job(job_id) == "needs_input"
    assert "missing" in jobs.get_job(job_id)["failure_reason"].lower()


def test_job_without_files_becomes_needs_input():
    _seed_trunk()
    job_id = jobs.create_job(trunk_id=87)

    assert job_runner.process_job(job_id) == "needs_input"
    assert "no source files" in jobs.get_job(job_id)["failure_reason"]


def test_non_received_jobs_are_left_alone():
    _seed_trunk()
    job_id = jobs.create_job(status="ready_for_review", trunk_id=87)

    assert job_runner.process_job(job_id) == "ready_for_review"


def test_filename_date_hint_that_disagrees_with_the_file_stops_needs_input(tmp_path):
    job_id = _make_job(tmp_path, [("ANI_10_28_2026_rates.csv", GOOD_CSV)])
    jobs.update_job_fields(job_id, effective_date="2026-10-28",
                           effective_date_source="filename_hint")

    status = job_runner.process_job(job_id)

    assert status == "needs_input"
    reason = jobs.get_job(job_id)["failure_reason"]
    assert "came from the filename" in reason and "2027-01-01" in reason


def test_filename_hint_with_no_date_in_the_file_is_used_and_labelled(tmp_path):
    csv_text = "Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur\n1201200,0.001,0.001,12,6\n"
    job_id = _make_job(tmp_path, [("rates_11_01_2026.csv", csv_text)])
    jobs.update_job_fields(job_id, effective_date="2026-11-01",
                           effective_date_source="filename_hint")

    status = job_runner.process_job(job_id)

    assert status == "ready_for_review"
    fields = _extracted(job_id)
    assert fields["effective_date"]["value"] == "2026-11-01"
    assert fields["effective_date"]["source"] == "filename_hint"
    warnings = [f for f in jobs.list_findings(job_id)
                if f["code"] == "filename_date_unconfirmed"]
    assert warnings and warnings[0]["severity"] == "warn"
    assert "came from the filename" in warnings[0]["message"]


def test_filename_hint_matching_the_file_date_adds_no_warning(tmp_path):
    csv_text = ("Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur,Effective Date\n"
                "1201200,0.001,0.001,12,6,2026-11-01\n")
    job_id = _make_job(tmp_path, [("rates_11_01_2026.csv", csv_text)])
    jobs.update_job_fields(job_id, effective_date="2026-11-01",
                           effective_date_source="filename_hint")

    assert job_runner.process_job(job_id) == "ready_for_review"
    assert not any(f["code"] == "filename_date_unconfirmed"
                   for f in jobs.list_findings(job_id))


def test_operator_date_with_no_file_date_adds_no_filename_warning(tmp_path):
    csv_text = "Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur\n1201200,0.001,0.001,12,6\n"
    job_id = _make_job(tmp_path, [("rates_11_01_2026.csv", csv_text)])
    jobs.update_job_fields(job_id, effective_date="2026-11-01",
                           effective_date_source="operator")

    assert job_runner.process_job(job_id) == "ready_for_review"
    assert not any(f["code"] == "filename_date_unconfirmed"
                   for f in jobs.list_findings(job_id))


def test_confirmed_operator_date_overrides_a_filename_hint(tmp_path):
    job_id = _make_job(tmp_path, [("ANI_10_28_2026_rates.csv", GOOD_CSV)])
    jobs.update_job_fields(job_id, effective_date="2026-10-28",
                           effective_date_source="operator")

    status = job_runner.process_job(job_id)

    assert status == "ready_for_review"
    assert jobs.get_job(job_id)["effective_date"] == "2026-10-28"
