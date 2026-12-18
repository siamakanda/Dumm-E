"""Carrier date handling: recognise the formats carriers actually write, emit ours."""
from __future__ import annotations

import datetime as dt
import re
from pathlib import Path

import config

# Carrier date layouts, tried in order. Moved here verbatim from mapper.py.
DATE_FORMATS = (
    "%Y-%m-%d %H:%M:%S",   # Fractel: 2026-11-01 00:00:00
    "%Y-%m-%dT%H:%M:%S",
    "%m/%d/%Y %H:%M",      # Fractel (older): 11/1/2026 0:00
    "%m/%d/%Y",            # BLC/CONVO: 11/2/2026
    "%m/%d/%y",            # BLC: 11/2/26
    "%Y-%m-%d",            # ISO: 2026-11-01
)


# Clock times a human might type at the assignment prompt, tried in order.
TIME_FORMATS = ("%H:%M", "%H:%M:%S", "%I:%M %p", "%I:%M%p", "%I %p")


def to_date(text: object) -> dt.date | None:
    """Parse any known carrier date format, or ``None`` when nothing matches."""
    value = str(text or "").strip()
    if not value:
        return None
    for fmt in DATE_FORMATS:
        try:
            return dt.datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    return None


def to_iso(text: object) -> str:
    """Parse a date and format it with ``EFFECTIVE_DATE_FORMAT``; raise when unparseable."""
    day = to_date(text)
    if day is None:
        raise ValueError(f"effective date must be a date like 11/14/2026 (got {text!r})")
    return day.strftime(config.EFFECTIVE_DATE_FORMAT)


def format_carrier_date(text: object) -> str:
    """Format a carrier date for the template, passing unknown text through untouched."""
    day = to_date(text)
    return day.strftime(config.EFFECTIVE_DATE_FORMAT) if day else str(text or "").strip()


def require_date(text: object) -> dt.date:
    """Parse a human date or raise the message the interactive prompt will show."""
    day = to_date(text)
    if day is None:
        raise ValueError(f"date must look like 11/14/2026 (got {text!r})")
    return day


def date_from_filename(name: object) -> str | None:
    """A date hinted by a rate-deck file name, as ISO (``YYYY-MM-DD``), or ``None``.

    Only clear 4-digit-year patterns are accepted (year-first ``2026-11-01`` / ``2026_11_02``,
    then US ``10_28_2026`` / ``11-01-2026``). A filename date is a convenience hint, never
    authoritative: the caller records it with ``filename_hint`` provenance so a different date
    inside the file is flagged instead of silently overridden.
    """
    base = Path(str(name or "")).name
    for pattern, order in (
        (r"(?<!\d)(20\d{2})[-_.](\d{1,2})[-_.](\d{1,2})(?!\d)", ("y", "m", "d")),
        (r"(?<!\d)(\d{1,2})[-_.](\d{1,2})[-_.](20\d{2})(?!\d)", ("m", "d", "y")),
    ):
        for match in re.finditer(pattern, base):
            parts = dict(zip(order, (int(group) for group in match.groups())))
            try:
                day = dt.date(parts["y"], parts["m"], parts["d"])
            except ValueError:
                continue
            return day.strftime(config.EFFECTIVE_DATE_FORMAT)
    return None


def utc_midnight(text: object) -> str:
    """A date as an ISO-8601 instant at 00:00 UTC, e.g. ``2026-12-01T00:00:00Z``."""
    day = require_date(text)
    return f"{day.isoformat()}T{config.ASSIGN_HOUR_UTC:02d}:00:00Z"


def display_date(text: object) -> str:
    """A date for humans, in ``DECK_NAME_DATE_FORMAT`` (MM/DD/YYYY)."""
    day = to_date(text)
    return day.strftime(config.DECK_NAME_DATE_FORMAT) if day else str(text or "").strip()


def require_time(text: object) -> dt.time:
    """Parse a clock time the way a human types it, or raise the message the prompt shows."""
    value = " ".join(str(text or "").strip().upper().split())
    for fmt in TIME_FORMATS:
        try:
            return dt.datetime.strptime(value, fmt).time()
        except ValueError:
            continue
    raise ValueError(f"time must look like 22:00 or 10:00 PM (got {text!r})")


def to_local_instant(date_text: object, time_text: object) -> str:
    """A local date + time as the queue's UTC instant (``YYYY-MM-DDTHH:MM:SSZ``).

    The user picks what their wall clock says; the queue stores UTC because that is what
    ``assignments`` compares against. Converting here - and only here - keeps the storage
    format, the unique constraint and every existing row untouched.
    """
    day = require_date(date_text)
    clock = require_time(time_text)
    local = dt.datetime.combine(day, clock).astimezone()
    return local.astimezone(dt.timezone.utc).strftime(config.UTC_FORMAT)


def display_local(text: object) -> str:
    """A timestamp rendered in the machine's own zone, ``MM/DD/YYYY HH:MM``.

    Accepts a stored UTC instant *and* the naive local time ``schtasks`` reports, so both
    backends can share one formatter without shifting a local value by the offset twice.
    """
    value = str(text or "").strip()
    if not value:
        return ""
    moment = _parse_instant(value)
    if moment is not None:
        return moment.astimezone().strftime("%m/%d/%Y %H:%M")
    try:
        moment = dt.datetime.fromisoformat(value)
    except ValueError:
        return value
    # systemd reports ``+00:00`` offsets; schtasks reports naive local time. Convert only the
    # aware value, or a local timestamp would be shifted by the offset a second time.
    if moment.tzinfo is not None:
        moment = moment.astimezone()
    return moment.strftime("%m/%d/%Y %H:%M")


def local_now_text() -> str:
    """The current local wall-clock time as ``HH:MM``, for pre-filling the time prompt."""
    return dt.datetime.now().strftime("%H:%M")


def _parse_instant(text: object) -> dt.datetime | None:
    value = str(text or "").strip()
    if not value:
        return None
    try:
        return dt.datetime.strptime(value, config.UTC_FORMAT).replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return None


def display_utc(text: object) -> str:
    """An ISO-8601 UTC instant as ``MM/DD/YYYY HH:MM UTC``; passes unknown text through."""
    moment = _parse_instant(text)
    if moment is None:
        return str(text or "").strip()
    return moment.strftime("%m/%d/%Y %H:%M UTC")
