"""Formula-injection guard shared by CSV exports and downloads."""
import csv
import io
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import csvsafe


def test_safe_cell_leaves_plain_text_and_numbers_alone():
    assert csvsafe.safe_cell(None) == ""
    assert csvsafe.safe_cell("NANPA") == "NANPA"
    assert csvsafe.safe_cell("0.0012") == "0.0012"
    assert csvsafe.safe_cell("-0.001") == "-0.001"
    assert csvsafe.safe_cell("+0.001") == "+0.001"
    assert csvsafe.safe_cell("123") == "123"


def test_safe_cell_prefixes_formula_like_cells():
    assert csvsafe.safe_cell("=cmd|' /C calc'!A0") == "'=cmd|' /C calc'!A0"
    assert csvsafe.safe_cell("+SUM(A1)") == "'+SUM(A1)"
    assert csvsafe.safe_cell("-2+3") == "'-2+3"
    assert csvsafe.safe_cell("@evil") == "'@evil"


def test_sanitize_csv_text_keeps_quoted_newlines_and_guards_formulas():
    text = 'prefix,note\n1201200,"NANPA\nNORTH"\n=evil,"plain"\n'

    cleaned = csvsafe.sanitize_csv_text(text)

    rows = list(csv.reader(io.StringIO(cleaned)))
    assert rows == [
        ["prefix", "note"],
        ["1201200", "NANPA\nNORTH"],
        ["'=evil", "plain"],
    ]
