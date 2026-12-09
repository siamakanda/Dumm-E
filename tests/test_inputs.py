"""Input resolution: named files vs the inbox drop folder."""
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import config
from cleaner import ARCHIVE_SUFFIXES as CLEANER_ARCHIVE_SUFFIXES
from cleaner import EXCEL_SUFFIXES as CLEANER_EXCEL_SUFFIXES
from inputs import INPUT_SUFFIXES, resolve_inputs, scan_folder
from pipeline import convert_files
from ui import console


def setup_function():
    """Assertions check wording, so pin plain ASCII with no colour codes."""
    console.configure(unicode=False, color=False)


def teardown_function():
    console.configure(unicode=None, color=None)


def test_named_files_are_returned_in_order(tmp_path):
    first = tmp_path / "a.csv"
    second = tmp_path / "b.xlsx"
    first.write_text("x", encoding="utf-8")
    second.write_text("x", encoding="utf-8")

    assert resolve_inputs([str(second), str(first)]) == [second, first]


def test_missing_named_file_is_a_clean_error(tmp_path):
    with pytest.raises(FileNotFoundError, match="file not found"):
        resolve_inputs([str(tmp_path / "nope.csv")])


def test_missing_files_are_all_named(tmp_path):
    with pytest.raises(FileNotFoundError) as caught:
        resolve_inputs([str(tmp_path / "one.csv"), str(tmp_path / "two.csv")])

    assert "one.csv" in str(caught.value) and "two.csv" in str(caught.value)


def test_scan_folder_only_returns_deck_files(tmp_path):
    for name in ("deck.csv", "deck.zip", "deck.xlsx", "notes.txt", "image.png"):
        (tmp_path / name).write_text("x", encoding="utf-8")
    (tmp_path / "sub").mkdir()

    found = [p.name for p in scan_folder(tmp_path)]

    assert found == ["deck.csv", "deck.xlsx", "deck.zip"]


def test_scan_folder_ignores_apple_double_files(tmp_path):
    (tmp_path / "rates.csv").write_text("x", encoding="utf-8")
    (tmp_path / "._rates.csv").write_text("metadata", encoding="utf-8")

    assert [p.name for p in scan_folder(tmp_path)] == ["rates.csv"]


def test_scan_folder_is_sorted(tmp_path):
    for name in ("b.csv", "a.csv", "c.csv"):
        (tmp_path / name).write_text("x", encoding="utf-8")

    assert [p.name for p in scan_folder(tmp_path)] == ["a.csv", "b.csv", "c.csv"]


def test_scan_folder_of_a_missing_directory_is_empty(tmp_path):
    assert scan_folder(tmp_path / "gone") == []


def test_no_arguments_scans_the_inbox(tmp_path, capsys):
    deck = config.INBOX_DIR / "dropped.csv"
    deck.write_text("x", encoding="utf-8")

    paths = resolve_inputs([])

    assert paths == [deck]
    out = capsys.readouterr().out
    assert "1 found" in out and "dropped.csv" in out


def test_empty_inbox_explains_what_to_do(capsys):
    with pytest.raises(FileNotFoundError) as caught:
        resolve_inputs([])

    message = str(caught.value)
    assert "no rate deck files" in message and "inbox" in message


def test_suffixes_cover_every_documented_type():
    assert set(INPUT_SUFFIXES) == {".csv", ".xlsx", ".zip"}
    assert ".xls" not in INPUT_SUFFIXES, "legacy .xls needs xlrd, which is not a dependency"


# --- legacy .xls is refused clearly, not crashed on -----------------------

def test_a_dot_xls_file_is_refused_with_a_useful_message(tmp_path):
    """openpyxl cannot read .xls and xlrd is not installed, so refuse at the door."""
    legacy = tmp_path / "old.xls"
    legacy.write_bytes(b"\xd0\xcf\x11\xe0")          # OLE2 header, not a zip

    with pytest.raises(ValueError, match="unsupported file type"):
        convert_files([legacy], billing_cycle="12/6", effective_date="11/1/2026",
                      out_dir=tmp_path / "out")


def test_dot_xls_is_not_offered_as_a_supported_type():
    assert ".xls" not in INPUT_SUFFIXES
    assert ".xls" not in CLEANER_ARCHIVE_SUFFIXES
    assert ".xls" not in CLEANER_EXCEL_SUFFIXES
