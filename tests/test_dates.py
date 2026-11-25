"""Carrier date parsing and formatting."""
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import config
from dates import DATE_FORMATS, format_carrier_date, to_date, to_iso


@pytest.mark.parametrize("text,expected", [
    ("11/2/2026", "2026-11-02"),
    ("11/1/2026", "2026-11-01"),
    ("11/1/2026 0:00", "2026-11-01"),
    ("2026-11-01 00:00:00", "2026-11-01"),
    ("2026-11-01T00:00:00", "2026-11-01"),
    ("11/2/26", "2026-11-02"),
    ("2026-11-01", "2026-11-01"),
])
def test_every_known_format_parses(text, expected):
    assert to_date(text) == to_date(expected)
    assert format_carrier_date(text) == expected


def test_every_declared_format_is_reachable():
    """The format list is the contract, so each entry must actually parse something."""
    samples = {
        "%Y-%m-%d %H:%M:%S": "2026-11-01 00:00:00",
        "%Y-%m-%dT%H:%M:%S": "2026-11-01T00:00:00",
        "%m/%d/%Y %H:%M": "11/1/2026 0:00",
        "%m/%d/%Y": "11/1/2026",
        "%m/%d/%y": "11/1/26",
        "%Y-%m-%d": "2026-11-01",
    }
    assert set(samples) == set(DATE_FORMATS)
    assert all(to_date(text) is not None for text in samples.values())


def test_blank_is_no_date():
    assert to_date("") is None
    assert to_date("   ") is None
    assert to_date(None) is None
    assert format_carrier_date("") == ""


def test_unparseable_text_passes_through_for_the_validator():
    assert format_carrier_date("not-a-date") == "not-a-date"


def test_to_iso_raises_with_a_readable_message():
    with pytest.raises(ValueError, match="effective date must be a date"):
        to_iso("sideways")


def test_to_iso_uses_the_configured_format():
    assert to_iso("11/14/2026") == "2026-11-14"
    assert config.EFFECTIVE_DATE_FORMAT == "%Y-%m-%d"
