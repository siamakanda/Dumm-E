"""The tiny last-used state store."""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import state


def test_get_returns_the_default_when_missing():
    assert state.get("last_trunk", "none") == "none"


def test_set_then_get_round_trips():
    state.set_value("last_trunk", "BTCL TNT TRUNK")

    assert state.get("last_trunk") == "BTCL TNT TRUNK"


def test_missing_file_is_an_empty_state():
    assert state.load() == {}
