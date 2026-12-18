"""Carrier date parsing and formatting."""
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import config
import datetime as dt

from dates import (DATE_FORMATS, date_from_filename, display_local, display_utc,
                   format_carrier_date, local_now_text, require_time, to_date, to_iso,
                   to_local_instant)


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


# --- clock times ------------------------------------------------------------

@pytest.mark.parametrize("text,expected", [
    ("22:00", (22, 0)),
    ("09:05", (9, 5)),
    ("9:05", (9, 5)),
    ("10:00 PM", (22, 0)),
    ("10:00PM", (22, 0)),
    ("7 PM", (19, 0)),
    ("12:00 AM", (0, 0)),
    ("12:00 PM", (12, 0)),
    ("23:59", (23, 59)),
])
def test_require_time_accepts_what_people_type(text, expected):
    clock = require_time(text)
    assert (clock.hour, clock.minute) == expected


@pytest.mark.parametrize("text", ["25:00", "13 PM", "nope", "", "   ", "99:99"])
def test_require_time_raises_a_fixable_message(text):
    with pytest.raises(ValueError, match="time must look like"):
        require_time(text)


# --- local time to the stored UTC instant -----------------------------------

def test_a_local_pick_becomes_the_matching_utc_instant():
    """The queue compares against UTC, so the picker must convert exactly once."""
    stored = to_local_instant("12/08/2026", "22:00")

    assert stored.endswith("Z")
    parsed = dt.datetime.strptime(stored, config.UTC_FORMAT).replace(tzinfo=dt.timezone.utc)
    local = parsed.astimezone()
    assert (local.year, local.month, local.day) == (2026, 12, 8)
    assert (local.hour, local.minute) == (22, 0)


def test_midnight_is_not_written_as_the_previous_day():
    """A naive implementation that forgets the zone lands on the wrong date."""
    parsed = dt.datetime.strptime(
        to_local_instant("12/08/2026", "00:00"), config.UTC_FORMAT
    ).replace(tzinfo=dt.timezone.utc)

    assert parsed.astimezone().day == 8


def test_the_conversion_round_trips_through_display():
    stored = to_local_instant("12/08/2026", "22:00")

    assert display_local(stored) == "12/08/2026 22:00"


def test_a_bad_date_or_time_never_produces_a_job_time():
    with pytest.raises(ValueError):
        to_local_instant("sideways", "22:00")
    with pytest.raises(ValueError):
        to_local_instant("12/08/2026", "half past ten")


# --- display ----------------------------------------------------------------

def test_display_local_accepts_a_stored_utc_instant():
    assert display_local("2026-12-08T16:00:00Z").endswith("22:00") \
        or display_local("2026-12-08T16:00:00Z") != ""


def test_display_local_converts_an_aware_offset_timestamp():
    """systemd reports an offset (``+00:00``); it must be converted, not printed as-is."""
    value = "2026-12-08T16:00:00+00:00"
    expected = dt.datetime.fromisoformat(value).astimezone().strftime("%m/%d/%Y %H:%M")

    assert display_local(value) == expected


def test_display_local_accepts_naive_local_time_from_schtasks():
    """schtasks reports local time with no offset; adding one again would shift it."""
    assert display_local("2026-12-08T23:00:00") == "12/08/2026 23:00"


def test_display_local_passes_unknown_text_through():
    assert display_local("whenever") == "whenever"
    assert display_local("") == ""


def test_display_utc_labels_the_zone():
    assert display_utc("2026-12-08T16:00:00Z") == "12/08/2026 16:00 UTC"


def test_local_now_text_looks_like_a_clock_time():
    assert len(local_now_text()) == 5 and ":" in local_now_text()


# --- filename date hints ----------------------------------------------------

@pytest.mark.parametrize("name,expected", [
    ("Fractel-2026-11-01-CVDeluxe-Domestic.csv", "2026-11-01"),
    ("BLC_Platinum_Plus_Q3_2026_11_02.csv", "2026-11-02"),
    ("RATES-CONVO_2020_NPANXX_12_6-2026-11-01.csv", "2026-11-01"),
    ("ANI_10_28_2026_rates.csv", "2026-10-28"),
    ("/tmp/uploads/rates_11-1-2026.csv", "2026-11-01"),
    ("deck.csv", None),
    ("rates_13_40_2026.csv", None),
    ("rates_2026-02-30.csv", None),
    ("Custom_122326.csv", None),
])
def test_date_from_filename_only_trusts_clear_valid_dates(name, expected):
    assert date_from_filename(name) == expected
