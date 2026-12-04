"""Carrier date handling: recognise the formats carriers actually write, emit ours."""
from __future__ import annotations

import datetime as dt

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


def utc_midnight(text: object) -> str:
    """A date as an ISO-8601 instant at 00:00 UTC, e.g. ``2026-12-01T00:00:00Z``."""
    day = require_date(text)
    return f"{day.isoformat()}T{config.ASSIGN_HOUR_UTC:02d}:00:00Z"


def display_date(text: object) -> str:
    """A date for humans, in ``DECK_NAME_DATE_FORMAT`` (MM/DD/YYYY)."""
    day = to_date(text)
    return day.strftime(config.DECK_NAME_DATE_FORMAT) if day else str(text or "").strip()


def display_utc(text: object) -> str:
    """An ISO-8601 UTC instant as ``MM/DD/YYYY HH:MM UTC``; passes unknown text through."""
    value = str(text or "").strip()
    try:
        moment = dt.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return value
    return moment.strftime("%m/%d/%Y %H:%M UTC")
