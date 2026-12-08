"""Turning a chosen interval into what each scheduler understands, and back."""
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import worker_schedule as ws


# --- normalise --------------------------------------------------------------

@pytest.mark.parametrize("given,expected", [
    (5, 5), (15, 15), (60, 60), (120, 120),
    (0, 5), (1, 5), (4, 5), (7, 5),
    (13, 15), (17, 15), (45, 30), (59, 60), (90, 60), (180, 120), (999, 120),
])
def test_normalise_snaps_to_an_allowed_slot(given, expected):
    """A saved or hand-edited value must never become a schedule we cannot express."""
    assert ws.normalise(given) == expected


def test_normalise_survives_junk():
    assert ws.normalise("15") == 15
    assert ws.normalise(None) == 120
    assert ws.normalise("nonsense") == 120


# --- labels -----------------------------------------------------------------

@pytest.mark.parametrize("minutes,expected", [
    (5, "every 5 minutes"),
    (15, "every 15 minutes"),
    (60, "every hour"),
    (120, "every 2 hours"),
])
def test_label_reads_naturally(minutes, expected):
    assert ws.label(minutes) == expected


@pytest.mark.parametrize("minutes,expected", [
    (5, "5 minutes"),
    (30, "30 minutes"),
    (60, "1 hour"),
    (120, "2 hours"),
])
def test_menu_label_is_short(minutes, expected):
    assert ws.menu_label(minutes) == expected


def test_labels_normalise_their_input():
    assert ws.label(13) == ws.label(15)
    assert ws.menu_label(61) == ws.menu_label(60)


# --- schtasks ---------------------------------------------------------------

@pytest.mark.parametrize("minutes,expected", [
    (5, ["/SC", "MINUTE", "/MO", "5"]),
    (15, ["/SC", "MINUTE", "/MO", "15"]),
    (30, ["/SC", "MINUTE", "/MO", "30"]),
    (60, ["/SC", "HOURLY", "/MO", "1"]),
    (120, ["/SC", "HOURLY", "/MO", "2"]),
])
def test_schtasks_args(minutes, expected):
    assert ws.schtasks_args(minutes) == expected


def test_schtasks_never_emits_an_unsupported_granularity():
    """Task Scheduler's minute repeat is finite; every slot we offer must be expressible."""
    for slot in (5, 10, 15, 20, 30, 60, 120):
        args = ws.schtasks_args(slot)
        assert args[0] == "/SC"
        assert args[1] in ("MINUTE", "HOURLY")
        assert int(args[3]) >= 1


# --- systemd ----------------------------------------------------------------

@pytest.mark.parametrize("minutes,expected", [
    (5, "*-*-* *:00/5:00"),
    (15, "*-*-* *:00/15:00"),
    (30, "*-*-* *:00/30:00"),
    (60, "hourly"),
    (120, "*-*-* 00/2:00:00"),
])
def test_on_calendar(minutes, expected):
    assert ws.on_calendar(minutes) == expected


def test_every_slot_round_trips_through_its_calendar_form():
    """The status panel reads the interval back out of the unit file it wrote."""
    import systemd_timer

    for slot in (5, 10, 15, 20, 30, 60, 120):
        assert systemd_timer._interval_from_calendar(ws.on_calendar(slot)) == slot


# --- helpers ----------------------------------------------------------------

@pytest.mark.parametrize("text,expected", [
    ("15", 15),
    ("0 Hour(s), 15 Minute(s)", 0),
    ("1 Hour(s), 0 Minute(s)", 1),
    ("no digits", None),
    ("", None),
])
def test_leading_int(text, expected):
    assert ws.leading_int(text) == expected
