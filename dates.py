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
