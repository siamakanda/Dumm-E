"""Custom column mapping: transforms in mapper, job runner profile lookup and scoping."""
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import db
import job_runner
import jobs
import learning
from cleaner import read_clean
from mapper import to_template

UNKNOWN_CSV = (
    "ColA,ColB,ColC,ColStart,ColInit,ColInc\n"
    "1201200,$0.12,$0.15,2027-01-01,12,6\n"
    "1201201,$0.20,$0.25,2027-01-01,12,6\n"
)
COLUMN_MAP = {
    "prefix": "ColA", "inter_rate": "ColB", "intra_rate": "ColC",
    "indeterminate_rate": None, "connect_fee": None, "init_duration": "ColInit",
    "increment": "ColInc", "grace_time": None, "effective_date": "ColStart",
}
TRANSFORMS = {"strip_currency": True, "rate_scale": "0.01"}


def _seed_trunks():
    conn = db.connect()
    try:
        with conn:
            conn.execute(
                "INSERT OR IGNORE INTO carriers(id, switch_carrier_id, name)"
                " VALUES (1, '59', 'BTCL Test Carrier')")
            conn.execute(
                "INSERT OR IGNORE INTO carriers(id, switch_carrier_id, name)"
                " VALUES (2, '60', 'Other Carrier')")
            conn.execute(
                "INSERT OR REPLACE INTO trunks"
                " (id, carrier_id, name, active_deck_id, synced_at)"
                " VALUES (87, 1, 'BTCL TNT TRUNK', 203, '2026-12-15T10:00:00Z')")
            conn.execute(
                "INSERT OR REPLACE INTO trunks"
                " (id, carrier_id, name, active_deck_id, synced_at)"
                " VALUES (88, 2, 'OTHER TRUNK', 204, '2026-12-15T10:00:00Z')")
    finally:
        conn.close()


def _job(tmp_path, name="unknown.csv", trunk_id=87, csv_text=UNKNOWN_CSV):
    _seed_trunks()
    job_id = jobs.create_job(trunk_id=trunk_id)
    path = tmp_path / name
    path.write_text(csv_text, encoding="utf-8")
    jobs.add_file(job_id, role="original", path=str(path), sha256="x" * 64,
                  size_bytes=len(csv_text), original_name=name)
    return job_id


def test_mapper_applies_explicit_column_map_and_transforms(tmp_path):
    path = tmp_path / "unknown.csv"
    path.write_text(UNKNOWN_CSV, encoding="utf-8")
    frame = read_clean(path)

    out = to_template(frame, {"column_map": COLUMN_MAP, "transforms": TRANSFORMS})

    first = out.iloc[0]
    assert first["prefix"] == "1201200"
    assert first["destination"] == "NANPA"
    assert first["inter_rate"] == "0.0012"
    assert first["intra_rate"] == "0.0015"
    assert first["indeterminate_rate"] == "0.0015"
    assert first["init_duration"] == "12" and first["increment"] == "6"
    assert first["effective_date"] == "2027-01-01"


def test_unknown_layout_goes_needs_input_until_mapped(tmp_path):
    job_id = _job(tmp_path)

    assert job_runner.process_job(job_id) == "needs_input"
    assert "Mapping tab" in jobs.get_job(job_id)["failure_reason"]


def test_job_specific_mapping_converts_without_remembering(tmp_path):
    job_id = _job(tmp_path)
    job_runner.process_job(job_id)
    jobs.update_job_fields(job_id, column_map_json=json.dumps(COLUMN_MAP),
                           transforms_json=json.dumps(TRANSFORMS))
    jobs.transition(job_id, "received", action="mapping_saved")

    assert job_runner.process_job(job_id) == "ready_for_review"
    job = jobs.get_job(job_id)
    assert job["effective_date"] == "2027-01-01"
    assert job["billing_cycle"] == "12/6"
    converted = next(f for f in jobs.list_files(job_id) if f["role"] == "converted")
    text = pathlib.Path(converted["path"]).read_text(encoding="utf-8")
    assert "1201200,NANPA,0.0012,0.0015,0.0015" in text


def test_saved_profile_lets_the_next_job_skip_needs_input_and_toggle_restores_it(tmp_path):
    job_id = _job(tmp_path)
    job_runner.process_job(job_id)
    headers = ["ColA", "ColB", "ColC", "ColStart", "ColInit", "ColInc"]
    profile_id = learning.save_profile(
        carrier_id=1, headers=headers, column_map=COLUMN_MAP, transforms=TRANSFORMS,
        confirmed_by="admin", source_job_id=job_id)

    next_job = _job(tmp_path, "second.csv")
    assert job_runner.process_job(next_job) == "ready_for_review"

    learning.set_profile_active(profile_id, 0)
    third = _job(tmp_path, "third.csv")
    assert job_runner.process_job(third) == "needs_input"


def test_profile_mapping_reused_globally_but_transforms_stay_carrier_scoped(tmp_path):
    job_id = _job(tmp_path)
    job_runner.process_job(job_id)
    headers = ["ColA", "ColB", "ColC", "ColStart", "ColInit", "ColInc"]
    learning.save_profile(carrier_id=1, headers=headers, column_map=COLUMN_MAP,
                          transforms=TRANSFORMS, confirmed_by="admin",
                          source_job_id=job_id)

    other_carrier_job = _job(tmp_path, "other.csv", trunk_id=88)

    assert job_runner.process_job(other_carrier_job) == "ready_for_review"
    converted = next(f for f in jobs.list_files(other_carrier_job) if f["role"] == "converted")
    text = pathlib.Path(converted["path"]).read_text(encoding="utf-8")
    # Column names were reused globally, but the carrier-1 rate scale/currency strip was not.
    assert "1201200,NANPA,$0.12" in text


def test_global_alias_resolves_a_different_layout_on_another_carrier(tmp_path):
    source_job = _job(tmp_path, "source.csv")
    learning.remember_mapping(carrier_id=1, headers=[
        "ColA", "ColB", "ColC", "ColStart", "ColInit", "ColInc"],
        column_map=COLUMN_MAP, transforms=TRANSFORMS, confirmed_by="admin",
        source_job_id=source_job)
    reordered = (
        "Extra,ColC,ColA,ColStart,ColB,ColInit,ColInc\n"
        "note,0.15,1201200,2027-01-01,0.12,12,6\n"
    )
    target = _job(tmp_path, "target.csv", trunk_id=88, csv_text=reordered)

    assert job_runner.process_job(target) == "ready_for_review"
    converted = next(f for f in jobs.list_files(target) if f["role"] == "converted")
    assert "1201200,NANPA,0.12,0.15,0.15" in pathlib.Path(
        converted["path"]).read_text(encoding="utf-8")


def test_remember_mapping_without_a_carrier_learns_global_aliases_only(tmp_path):
    source_job = _job(tmp_path, "source.csv")
    result = learning.remember_mapping(
        carrier_id=None, headers=["ColA", "ColB", "ColC", "ColStart", "ColInit", "ColInc"],
        column_map=COLUMN_MAP, transforms=TRANSFORMS, confirmed_by="admin",
        source_job_id=source_job)

    assert result["profile_id"] is None
    assert result["global_alias_ids"]
    assert learning.list_profiles() == []
    assert learning.resolve_global_mapping(
        ["ColA", "ColB", "ColC", "ColStart", "ColInit", "ColInc"])["prefix"] == "ColA"
