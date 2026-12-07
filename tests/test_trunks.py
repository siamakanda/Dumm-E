"""Trunk selection: exact match, menu fallback, and every way it can refuse."""
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

from trunks import choose_trunk
from ui import console

CARRIERS = [{"id": 1, "name": "BTCL"}, {"id": 2, "name": "Instacall"}]
TRUNKS = [
    {"id": 10, "carrier_id": 1, "name": "BTCL TNT TRUNK", "tech_prefix": "6060"},
    {"id": 11, "carrier_id": 2, "name": "USA CONVO (C)", "tech_prefix": ""},
]


class FakePortal:
    def __init__(self, carriers=None, trunks=None):
        self._carriers = CARRIERS if carriers is None else carriers
        self._trunks = TRUNKS if trunks is None else trunks

    def list_carriers(self):
        return list(self._carriers)

    def list_trunks(self, carrier_id=None):
        return list(self._trunks)


def menu_answer(value):
    return lambda _question: value


def setup_function():
    """Assertions check wording, so pin plain ASCII with no colour codes."""
    console.configure(unicode=False, color=False)


def teardown_function():
    console.configure(unicode=None, color=None)


def test_exact_name_returns_the_trunk_and_its_carrier():
    trunk, carrier = choose_trunk(FakePortal(), "BTCL TNT TRUNK", menu_answer("1"))

    assert trunk["id"] == 10
    assert carrier == "BTCL"


def test_match_ignores_case_and_padding():
    trunk, _ = choose_trunk(FakePortal(), "  btcl tnt trunk ", menu_answer("1"))

    assert trunk["id"] == 10


def test_unknown_name_is_an_error():
    with pytest.raises(ValueError, match="not found") as caught:
        choose_trunk(FakePortal(), "NOPE", menu_answer("1"))

    assert "BTCL TNT TRUNK" in str(caught.value)


def test_no_trunks_at_all_is_an_error():
    with pytest.raises(ValueError, match="no trunks found"):
        choose_trunk(FakePortal(trunks=[]), None, menu_answer("1"))


def test_menu_lists_carrier_and_tech_prefix(capsys):
    choose_trunk(FakePortal(), None, menu_answer("1"))

    out = capsys.readouterr().out
    assert "Select the trunk" in out
    assert "BTCL" in out and "BTCL TNT TRUNK" in out
    assert "prefix 6060" in out
    assert "Instacall" in out and "USA CONVO (C)" in out


def test_menu_selection_returns_that_trunk():
    trunk, carrier = choose_trunk(FakePortal(), None, menu_answer("2"))

    assert trunk["id"] == 11
    assert carrier == "Instacall"


@pytest.mark.parametrize("bad", ["0", "3", "abc", ""])
def test_invalid_menu_selection_is_an_error(bad):
    with pytest.raises(ValueError, match="invalid trunk selection"):
        choose_trunk(FakePortal(), None, menu_answer(bad))


def test_duplicate_name_across_carriers_falls_back_to_the_menu(capsys):
    """Ambiguous names must be decided by a human, not by picking the first one."""
    ambiguous = [
        {"id": 10, "carrier_id": 1, "name": "SHARED", "tech_prefix": ""},
        {"id": 11, "carrier_id": 2, "name": "SHARED", "tech_prefix": ""},
    ]

    trunk, carrier = choose_trunk(FakePortal(trunks=ambiguous), "SHARED", menu_answer("2"))

    assert trunk["id"] == 11
    assert carrier == "Instacall"
    assert "Select the trunk" in capsys.readouterr().out


def test_trunk_without_a_name_is_ignored():
    unnamed = TRUNKS + [{"id": 12, "carrier_id": 1, "name": ""}]

    trunk, _ = choose_trunk(FakePortal(trunks=unnamed), "BTCL TNT TRUNK", menu_answer("1"))

    assert trunk["id"] == 10


def test_menu_uses_interactive_selector_when_available():
    class _SelectAsk:
        def __init__(self):
            self.options = []

        def __call__(self, _q):
            raise AssertionError("expected select() to be used")

        def select(self, _question, options, **_):
            self.options = list(options)
            return self.options[1]

    selector = _SelectAsk()
    trunk, carrier = choose_trunk(FakePortal(), None, selector)

    assert trunk["id"] == 11
    assert carrier == "Instacall"
    assert len(selector.options) == 2


# --- the filter prompt (>15 trunks) ----------------------------------------

def many_trunks(count=20):
    return [{"id": 100 + i, "carrier_id": 1, "name": f"TRUNK {i:02d}", "tech_prefix": ""}
            for i in range(count)]


def test_filter_prompt_has_context_above_it(capsys):
    """It used to be the first thing on screen - a prompt with nothing to filter against."""
    trunk = choose_trunk(FakePortal(trunks=many_trunks()), None, _FilterAsk(""))[0]

    out = capsys.readouterr().out
    assert "20 trunk(s)" in out
    assert trunk["id"] == 100


class _FilterAsk:
    """Answers the filter, then picks through select()."""

    def __init__(self, query, index=0):
        self.query = query
        self.index = index

    def __call__(self, _question):
        return self.query

    def select(self, _question, options, **_):
        return options[self.index]


def test_filtering_narrows_the_options():
    ask = _FilterAsk("TRUNK 07")

    trunk = choose_trunk(FakePortal(trunks=many_trunks()), None, ask)[0]

    assert trunk["id"] == 107


def test_a_filter_matching_one_trunk_picks_it_without_a_menu():
    """No point showing a one-item list."""
    trunk = choose_trunk(FakePortal(trunks=many_trunks()), None, _FilterAsk("TRUNK 03"))[0]

    assert trunk["id"] == 103


def test_a_filter_matching_nothing_warns_and_shows_all(capsys):
    ask = _FilterAsk("zzz", index=0)

    trunk = choose_trunk(FakePortal(trunks=many_trunks()), None, ask)[0]

    assert trunk["id"] == 100
    assert "no trunk matches 'zzz'" in capsys.readouterr().out
