"""CSV export of the run log: assignments + deck responses (§4.1)."""
import csv
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import assignments
import config
from export import ASSIGNMENT_COLUMNS, DECK_COLUMNS, export_run_log


def _seed_assignment(deck_id=412, deck_name="BTCL TNT 12/01/2026", trunk_id=87,
                     trunk_name="BTCL TNT TRUNK"):
    job_id = assignments.schedule(deck_id=deck_id, deck_name=deck_name, trunk_id=trunk_id,
                                  trunk_name=trunk_name, run_at="2026-12-01T00:00:00Z")
    conn = assignments.connect()
    try:
        assignments.set_previous_deck(job_id, 203, conn=conn)
        assignments.claim(job_id, "2026-12-01T00:00:00Z", conn=conn)
        assignments.finish(job_id, assignments.DONE, conn=conn)
    finally:
        conn.close()
    return job_id


def _read(path):
    with open(path, encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def test_export_writes_both_csvs_with_headers(tmp_path):
    _seed_assignment()
    pathlib.Path(config.DECK_RESPONSES).write_text(
        json.dumps({"id": 252, "name": "BTCL TNT 12/31/2028", "lrn_billing": True,
                    "reload_pushed": True, "created_at": "2026-12-15T15:43:14Z"}) + "\n",
        encoding="utf-8")

    paths = export_run_log(tmp_path / "out")

    assert [p.name for p in paths] == ["assignments.csv", "deck_responses.csv"]
    jobs = _read(paths[0])
    decks = _read(paths[1])
    assert set(jobs[0]) == set(ASSIGNMENT_COLUMNS)
    assert set(decks[0]) == set(DECK_COLUMNS)
    assert jobs[0]["deck_id"] == "412"
    assert jobs[0]["status"] == "done"
    assert jobs[0]["previous_deck_id"] == "203"
    assert decks[0]["id"] == "252"
    assert decks[0]["name"] == "BTCL TNT 12/31/2028"


def test_exported_cells_are_safe_against_formula_injection(tmp_path):
    _seed_assignment(deck_name="=cmd|calc")

    paths = export_run_log(tmp_path / "out")
    jobs = _read(paths[0])

    assert jobs[0]["deck_name"] == "'=cmd|calc"


def test_empty_logs_still_write_headers(tmp_path):
    paths = export_run_log(tmp_path / "out")

    for path in paths:
        text = path.read_text(encoding="utf-8")
        assert text.strip()
        assert len(text.strip().splitlines()) == 1


def test_export_uses_the_configured_exports_dir():
    _seed_assignment()

    paths = export_run_log()

    assert paths[0].parent == pathlib.Path(config.EXPORTS_DIR)
