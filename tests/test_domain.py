"""Deck naming, billing-cycle parsing and the "needs a billing cycle" question."""
import pathlib
import sys

import pandas as pd
import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

from domain import (
    Conversion,
    MissingInput,
    UnknownLayout,
    build_deck_name,
    needs_billing_cycle,
    parse_billing_cycle,
)


# --- deck name --------------------------------------------------------------

def test_deck_name_strips_the_trailing_word_trunk():
    assert build_deck_name("BTCL TNT TRUNK", "2026-11-14") == "BTCL TNT 11/14/2026"


def test_deck_name_keeps_a_trunk_name_without_that_word():
    assert build_deck_name("USA CONVO (C)", "11/14/2026") == "USA CONVO (C) 11/14/2026"


def test_deck_name_is_none_without_a_date():
    assert build_deck_name("BTCL TNT TRUNK", "") is None
    assert build_deck_name("BTCL TNT TRUNK", None) is None


def test_deck_name_is_none_for_an_unparseable_date():
    assert build_deck_name("BTCL TNT TRUNK", "whenever") is None


def test_deck_name_drops_trunk_case_insensitively_and_keeps_inner_word():
    assert build_deck_name("TRUNK BTCL trunk", "2026-01-02") == "TRUNK BTCL 01/02/2026"


# --- billing cycle ---------------------------------------------------------

@pytest.mark.parametrize("value,expected", [
    ("12/6", (12, 6)),
    (" 6 / 6 ", (6, 6)),
    ((1, 1), (1, 1)),
    ([60, 60], (60, 60)),
])
def test_parse_billing_cycle_accepts(value, expected):
    assert parse_billing_cycle(value) == expected


@pytest.mark.parametrize("bad", ["", "12-6", "0/6", "12/0", "a/b", "12/6/1", None])
def test_parse_billing_cycle_rejects_garbage(bad):
    with pytest.raises(ValueError):
        parse_billing_cycle(bad)


# --- needs_billing_cycle ---------------------------------------------------

def _frame(*columns):
    return pd.DataFrame({name: [""] for name in columns})


def test_needs_cycle_when_both_columns_are_absent():
    assert needs_billing_cycle(_frame("Prefix", "Inter Rate", "Intra Rate")) is True


def test_needs_cycle_when_one_column_is_absent():
    assert needs_billing_cycle(_frame("Prefix", "Inter Rate", "Intra Rate", "Min Dur")) is True


def test_needs_cycle_when_a_value_is_blank():
    frame = pd.DataFrame({
        "Prefix": ["1201200"], "Inter Rate": ["0.001"], "Intra Rate": ["0.001"],
        "Min Dur": ["12"], "Inc Dur": [""],
    })
    assert needs_billing_cycle(frame) is True


def test_does_not_need_cycle_when_both_are_present_and_filled():
    frame = pd.DataFrame({
        "Prefix": ["1201200"], "Inter Rate": ["0.001"], "Intra Rate": ["0.001"],
        "Min Dur": ["12"], "Inc Dur": ["6"],
    })
    assert needs_billing_cycle(frame) is False


# --- the small vocabulary types --------------------------------------------

def test_conversion_defaults_are_empty_and_falsy():
    empty = Conversion()

    assert empty.written_paths == [] and empty.issues == []
    assert empty.rows == 0 and empty.merged is False and empty.effective_date is None


def test_domain_errors_are_value_errors():
    """The CLI catches ValueError, so these must stay ValueErrors."""
    assert issubclass(UnknownLayout, ValueError)
    assert issubclass(MissingInput, ValueError)
