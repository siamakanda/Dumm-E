"""Each validator check on its own, so a failure points at one rule."""
import pathlib
import sys

import pandas as pd
import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

from mapper import TEMPLATE_COLUMNS
from validator import (
    _check_connect_fee,
    _check_effective_date,
    _check_formula_injection,
    _check_grace_time,
    _check_high_rate,
    _check_int_fields,
    _check_prefixes,
    _check_rates,
    _check_shape,
    validate,
)


def good_row(prefix="1201200", inter="0.001", intra="0.001", ind="0.001",
             fee="0", duration="12", inc="6", grace="", date="2099-11-01"):
    return [prefix, "NANPA", inter, intra, ind, fee, duration, inc, grace, date]


def deck(*rows):
    return pd.DataFrame(list(rows) or [good_row()], columns=TEMPLATE_COLUMNS, dtype=str)


def codes(issues):
    return [issue.code for issue in issues]


def run_check(check, frame):
    issues = []
    check(frame, issues)
    return issues


# --- shape -----------------------------------------------------------------

def test_shape_accepts_a_good_deck():
    issues = []
    assert _check_shape(deck(), issues) is True
    assert issues == []


def test_shape_reports_a_wrong_header():
    frame = deck().drop(columns=["grace_time"])
    issues = []

    assert _check_shape(frame, issues) is True          # the columns still exist, order is wrong
    assert "header_mismatch" in codes(issues)


def test_shape_reports_missing_required_columns_and_stops():
    frame = pd.DataFrame({"prefix": ["1201200"]})
    issues = []

    assert _check_shape(frame, issues) is False
    assert "missing_columns" in codes(issues)


def test_shape_reports_an_empty_deck_and_stops():
    issues = []

    assert _check_shape(pd.DataFrame(columns=TEMPLATE_COLUMNS, dtype=str), issues) is False
    assert "empty_deck" in codes(issues)


# --- prefixes --------------------------------------------------------------

def test_prefixes_accept_a_npanxx_code():
    assert run_check(_check_prefixes, deck()) == []


def test_prefixes_reject_non_digits_and_point_at_the_row():
    issues = run_check(_check_prefixes, deck(good_row(), good_row(prefix="12a0120")))

    assert "bad_prefix" in codes(issues)
    assert issues[0].rows == [1]


def test_prefixes_warn_on_an_unusual_length_without_blocking():
    issues = run_check(_check_prefixes, deck(good_row(prefix="2201200")))

    assert codes(issues) == ["prefix_length"]
    assert issues[0].level == "warn"


def test_prefixes_reject_a_duplicate():
    issues = run_check(_check_prefixes, deck(good_row(), good_row()))

    assert "duplicate_prefix" in codes(issues)
    assert issues[0].rows == [0, 1]


# --- rates -----------------------------------------------------------------

def test_rates_accept_negative_free_values():
    assert run_check(_check_rates, deck()) == []


def test_rates_flag_an_empty_cell():
    issues = run_check(_check_rates, deck(good_row(inter="")))

    assert "empty_rate" in codes(issues)


def test_rates_flag_garbage_and_negatives():
    issues = run_check(_check_rates, deck(good_row(inter="abc"), good_row(prefix="1201201",
                                                                         intra="-1")))

    assert "bad_rate" in codes(issues)
    assert all(issue.level == "error" for issue in issues)


def test_rates_flag_non_finite_values():
    issues = run_check(_check_rates, deck(good_row(ind="Infinity")))

    assert "bad_rate" in codes(issues)


def test_rates_keep_exact_text_micro_rates():
    assert run_check(_check_rates, deck(good_row(inter="0.00001", intra="0.0012",
                                                ind="0.0012"))) == []


# --- integer fields -------------------------------------------------------

def test_int_fields_accept_positive_integers():
    assert run_check(_check_int_fields, deck()) == []


@pytest.mark.parametrize("kwargs", [{"duration": "0"}, {"inc": "x"}, {"duration": "-6"},
                                    {"inc": "1.5"}, {"duration": ""}])
def test_int_fields_reject_anything_but_a_positive_integer(kwargs):
    assert "bad_int_field" in codes(run_check(_check_int_fields, deck(good_row(**kwargs))))


# --- connect fee / grace time --------------------------------------------

def test_connect_fee_accepts_zero_and_blank():
    assert run_check(_check_connect_fee, deck(good_row(fee="0"))) == []
    assert run_check(_check_connect_fee, deck(good_row(fee=""))) == []


def test_connect_fee_rejects_text():
    assert "bad_connect_fee" in codes(run_check(_check_connect_fee, deck(good_row(fee="free"))))


def test_grace_time_accepts_blank_and_whole_seconds():
    assert run_check(_check_grace_time, deck(good_row(grace=""))) == []
    assert run_check(_check_grace_time, deck(good_row(grace="0"))) == []


@pytest.mark.parametrize("value", ["abc", "-1", "1.5"])
def test_grace_time_rejects_non_whole_values(value):
    assert "bad_grace_time" in codes(run_check(_check_grace_time, deck(good_row(grace=value))))


# --- effective date -------------------------------------------------------

def test_effective_date_accepts_iso():
    assert run_check(_check_effective_date, deck(good_row(date="2099-11-01"))) == []


def test_effective_date_warns_when_entirely_blank():
    issues = run_check(_check_effective_date, deck(good_row(date="")))

    assert codes(issues) == ["missing_effective_date"]
    assert issues[0].level == "warn"


def test_effective_date_warns_when_partially_blank():
    issues = run_check(_check_effective_date,
                       deck(good_row(prefix="1201200", date="2099-11-01"),
                            good_row(prefix="1201201", date="")))

    assert "partial_effective_date" in codes(issues)
    assert issues[0].level == "warn"


def test_effective_date_warns_when_in_the_past():
    issues = run_check(_check_effective_date, deck(good_row(date="2000-01-01")))

    assert "past_effective_date" in codes(issues)
    assert issues[0].level == "warn"


def test_effective_date_rejects_other_formats():
    assert "bad_effective_date" in codes(
        run_check(_check_effective_date, deck(good_row(date="11/01/2026"))))


# --- the composed checks --------------------------------------------------

def test_validate_returns_nothing_for_a_clean_deck():
    assert validate(deck()) == []


def test_validate_stops_early_when_the_shape_is_wrong():
    """Missing columns are fatal, so the row-level checks must not run on top."""
    issues = validate(pd.DataFrame({"prefix": ["1201200"]}))

    assert codes(issues) == ["header_mismatch", "missing_columns"]


def test_validate_runs_the_checks_in_a_stable_order():
    """The run log must not reshuffle when unrelated rules are added."""
    frame = deck(good_row(prefix="12a0120", inter="abc", duration="0", fee="x", grace="y",
                          date="nope"))

    order = codes(validate(frame))

    assert order[0] == "bad_prefix"
    assert order.index("bad_int_field") < order.index("bad_connect_fee")
    assert order.index("bad_connect_fee") < order.index("bad_grace_time")
    assert order.index("bad_grace_time") < order.index("bad_effective_date")


def test_validate_never_raises_on_an_odd_but_shaped_deck():
    frame = deck(good_row(prefix=" 1201200 ", inter=" 0.001 "))
    assert validate(frame) == []


# --- the prefix_length warning says how many, and which --------------------
#
# Found in a real run: "prefix is not 7 digits starting with '1' (NPANXX) - confirm before upload
# (rows 0, 793, ...)". It never said whether one row or ten thousand were wrong, nor what the odd
# values looked like, so it could not be acted on.

def _prefix_warning(*prefixes):
    hits = [issue for issue in run_check(_check_prefixes, deck(*[good_row(prefix=p) for p in prefixes]))
            if issue.code == "prefix_length"]
    return hits[0] if hits else None


def test_the_warning_states_how_many_of_how_many():
    issue = _prefix_warning("1201200", "555", "1201201", "1")

    assert "2 of 4" in issue.message


def test_the_warning_shows_example_values():
    """Real values are the actionable part - a count alone still needs a search."""
    issue = _prefix_warning("1201200", "555", "1", "1201201")

    assert "555" in issue.message


def test_the_warning_says_what_happens_to_them():
    assert "upload as-is" in _prefix_warning("1201200", "555").message


def test_the_warning_stays_a_warning():
    """Unusual prefix shapes inform; they must never block a valid upload."""
    assert _prefix_warning("1201200", "555").level == "warn"


def test_a_clean_deck_has_no_prefix_warning():
    assert _prefix_warning("1201200", "1201201") is None


# --- formula injection (PROJECT_PLAN 4.2 #10) -------------------------------

@pytest.mark.parametrize("payload", ["=cmd|calc", "+cmd", "-cmd", "@cmd"])
def test_formula_cells_are_rejected(payload):
    frame = deck(good_row())
    frame.loc[0, "destination"] = payload

    issues = run_check(_check_formula_injection, frame)

    assert [issue.code for issue in issues] == ["formula_injection"]
    assert issues[0].level == "error"
    assert issues[0].rows == [0]


def test_real_numbers_starting_with_a_sign_are_allowed():
    """-0.001 and +0.001 are numbers, not formulas; they must not be flagged."""
    frame = deck(good_row(inter="-0.001", intra="+0.001"))

    assert run_check(_check_formula_injection, frame) == []


def test_formula_injection_in_a_text_field_is_caught():
    frame = deck(good_row(grace="=1+1"))

    issues = run_check(_check_formula_injection, frame)

    assert issues and issues[0].code == "formula_injection"


def test_a_clean_deck_has_no_formula_issue():
    assert "formula_injection" not in codes(validate(deck()))


# --- high rate warning (PROJECT_PLAN 4.4) -----------------------------------

def test_a_rate_above_the_threshold_warns():
    frame = deck(good_row(inter="0.60"))

    issues = run_check(_check_high_rate, frame)

    assert [issue.code for issue in issues] == ["high_rate"]
    assert issues[0].level == "warn"
    assert issues[0].rows == [0]


def test_a_rate_at_the_threshold_is_not_high():
    frame = deck(good_row(inter="0.50"))            # default MAX_RATE_WARN is 0.50; strict >

    assert run_check(_check_high_rate, frame) == []


def test_high_rate_threshold_is_configurable(monkeypatch):
    monkeypatch.setattr("config.MAX_RATE_WARN", 1.0)

    assert run_check(_check_high_rate, deck(good_row(inter="0.60"))) == []


def test_a_normal_deck_has_no_high_rate_warning():
    assert "high_rate" not in codes(validate(deck()))
