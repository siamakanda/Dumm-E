"""Control-panel read-only views: clipping, badges, notes and deck history."""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import config
import panel


def test_short_clips_long_names_and_leaves_short_ones():
    assert panel.short("BTCL TNT TRUNK", 30) == "BTCL TNT TRUNK"
    assert panel.short("A very long trunk name indeed", 10) == "A very ..."
    assert panel.short(None, 5) == ""


def test_count_value_bolds_nonzero_and_dims_empty():
    empty = panel.count_value(0, "file(s)", "empty")
    present = panel.count_value(2, "file(s)", "empty")

    assert "empty" in empty
    assert "2 file(s)" in present


def test_badge_text_maps_levels():
    assert panel.badge_text("ok") == "OK"
    assert panel.badge_text("warn") == "WARN"
    assert panel.badge_text("fail") == "FAIL"
    assert panel.badge_text("other") == "N/A"


def test_assignment_note_lists_failed_first_then_pending():
    assert panel.assignment_note({"failed": 2, "pending": 3}) == "2 Failed  3 Pending"
    assert panel.assignment_note({"failed": 0, "pending": 0}) == ""


def test_menu_notes_keys_and_inbox_wording():
    notes = panel.menu_notes({"files": 3, "worker_text": "ok", "failed": 1, "pending": 2,
                              "worker": None})

    assert notes["convert"] == "Inbox: 3 file(s)"
    assert notes["assignments"] == "1 Failed  2 Pending"
    assert notes["worker"] == "ok"

    quiet = panel.menu_notes({"files": 0, "worker_text": "", "failed": 0, "pending": 0,
                              "worker": None})
    assert quiet["convert"] == ""


def test_deck_records_reads_valid_lines_and_skips_corrupt_ones(tmp_path, monkeypatch):
    path = tmp_path / "deck_responses.jsonl"
    path.write_text('{"id": 1, "name": "D1"}\nnot json\n\n{"id": 2, "name": "D2"}\n',
                    encoding="utf-8")
    monkeypatch.setattr(config, "DECK_RESPONSES", path)

    assert panel.deck_records() == [
        {"id": 1, "name": "D1"},
        {"id": 2, "name": "D2"},
    ]


def test_deck_records_returns_empty_when_no_file(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DECK_RESPONSES", tmp_path / "missing.jsonl")

    assert panel.deck_records() == []


def test_assignment_cells_include_status_badge_and_trunk():
    row = {"id": 5, "status": "done", "run_at": "2026-12-01T00:00:00Z",
           "deck_name": "BTCL TNT 12/01/2026", "deck_id": 412,
           "trunk_name": "BTCL TNT TRUNK"}

    cells = panel.assignment_cells(row)

    assert cells[0] == "5"
    assert "done" in cells[2]
    assert "#412" in cells[3]
    assert cells[4] == "BTCL TNT TRUNK"
