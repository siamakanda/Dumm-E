"""The run log printed before anything is created on the switch."""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

from domain import Conversion
from report import print_first_error, print_report
from ui import console
from validator import Issue

TRUNK = {"id": 10, "name": "BTCL TNT TRUNK"}


def setup_function():
    """Tests assert on wording, so pin plain ASCII with no colour codes."""
    console.configure(unicode=False, color=False)


def teardown_function():
    console.configure(unicode=None, color=None)


def conversion(**overrides):
    base = dict(written_paths=[], issues=[], rows=0, merged=False, effective_date=None)
    base.update(overrides)
    return Conversion(**base)


def test_report_shows_trunk_carrier_and_deck_name(capsys):
    print_report(TRUNK, "BTCL", "BTCL TNT 11/14/2026",
                 conversion(written_paths=[pathlib.Path("a.converted.csv")], rows=3,
                            effective_date="2026-11-14"))

    out = capsys.readouterr().out
    assert "BTCL TNT TRUNK" in out
    assert "BTCL" in out                      # the carrier name
    assert "BTCL TNT 11/14/2026" in out
    assert "2026-11-14" in out


def test_report_always_announces_lrn_billing(capsys):
    print_report(TRUNK, "BTCL", None, conversion())

    out = capsys.readouterr().out
    assert "LRN billing" in out and "on" in out


def test_report_lists_files_and_row_count(capsys):
    print_report(TRUNK, "BTCL", "BTCL TNT 11/14/2026",
                 conversion(written_paths=[pathlib.Path("one.csv"), pathlib.Path("two.csv")],
                            rows=1234))

    out = capsys.readouterr().out
    assert "one.csv" in out and "two.csv" in out
    assert "1,234" in out


def test_report_marks_a_merged_deck(capsys):
    print_report(TRUNK, "BTCL", None, conversion(merged=True, rows=2))

    assert "(merged)" in capsys.readouterr().out


def test_report_says_when_no_files_were_written(capsys):
    print_report(TRUNK, "BTCL", None, conversion())

    out = capsys.readouterr().out
    assert "no files written" in out
    assert "needs an effective date" in out


def test_report_prints_every_issue(capsys):
    issues = [Issue("error", "bad_rate", "inter_rate must be a number >= 0", [3]),
              Issue("warn", "prefix_length", "prefix is not 7 digits")]

    print_report(TRUNK, "BTCL", None, conversion(issues=issues))

    out = capsys.readouterr().out
    assert "bad_rate" in out
    assert "rows 3" in out
    assert "prefix_length" in out


def test_report_says_checks_passed_for_a_clean_deck(capsys):
    print_report(TRUNK, "BTCL", None, conversion())

    assert "Checks" in capsys.readouterr().out


def test_report_counts_errors_and_warnings(capsys):
    issues = [Issue("error", "bad_rate", "bad"),
              Issue("warn", "prefix_length", "odd"),
              Issue("warn", "missing_effective_date", "none")]

    print_report(TRUNK, "BTCL", None, conversion(issues=issues))

    out = capsys.readouterr().out
    assert "1 error" in out
    assert "2 warnings" in out


def test_report_puts_the_title_first(capsys):
    print_report(TRUNK, "BTCL", None, conversion())

    lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert "Run Summary" in lines[0]


def test_report_fields_share_one_label_column(capsys):
    """Every value must start at the same column, or the log is unreadable."""
    print_report(TRUNK, "BTCL", "BTCL TNT 11/14/2026", conversion(effective_date="2026-11-14"))

    values = ["BTCL TNT TRUNK", "BTCL TNT 11/14/2026", "2026-11-14", "no files written"]
    columns = set()
    for line in capsys.readouterr().out.splitlines():
        for value in values:
            index = line.find(value)
            if index > 0:
                columns.add(index)
    assert len(columns) == 1


def test_first_error_goes_to_stderr_and_says_nothing_was_uploaded(capsys):
    issues = [Issue("warn", "prefix_length", "just a warning"),
              Issue("error", "bad_rate", "inter_rate must be a number >= 0")]

    print_first_error(issues)

    err = capsys.readouterr().err
    assert "conversion failed" in err
    assert "bad_rate" in err
    assert "nothing was uploaded." in err


def test_first_error_with_no_error_issue_still_explains(capsys):
    print_first_error([])

    assert "no files written" in capsys.readouterr().err

# --- the converted-row preview ---------------------------------------------

PREVIEW = [("1201200", "NANPA", "0.0012", "0.0012", "0.0012", "0", "12", "6", "", "")]


def test_the_run_summary_shows_the_first_rows(capsys):
    """A row count is not reviewable; the actual prefixes and rates are."""
    print_report(TRUNK, "BTCL", "BTCL TNT 11/14/2026",
                 conversion(rows=1, preview=list(PREVIEW)))

    out = capsys.readouterr().out
    assert "first rows" in out
    assert "1201200" in out
    assert "NANPA" in out


def test_the_preview_is_capped_and_says_how_many_remain(capsys):
    print_report(TRUNK, "BTCL", None, conversion(rows=500, preview=list(PREVIEW)))

    assert "and 499 more" in capsys.readouterr().out


def test_no_preview_means_no_preview_section(capsys):
    print_report(TRUNK, "BTCL", None, conversion(rows=0))

    assert "first rows" not in capsys.readouterr().out


def test_the_preview_shows_init_and_increment(capsys):
    print_report(TRUNK, "BTCL", None, conversion(rows=1, preview=list(PREVIEW)))

    assert "12/6" in capsys.readouterr().out


def test_pipeline_produces_a_preview_from_a_real_conversion(tmp_path):
    """The preview must come from the converted frames, not be hand-set by the caller."""
    from pipeline import convert_files

    deck = tmp_path / "rates.csv"
    deck.write_text("Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur\n"
                    "1201200,0.001,0.001,12,6\n"
                    "1201201,0.002,0.002,12,6\n", encoding="utf-8")

    result = convert_files([deck], effective_date="11/14/2026", out_dir=tmp_path / "out")

    assert len(result.preview) == 2
    assert result.preview[0][0] == "1201200"
    assert result.preview[0][1] == "NANPA"
