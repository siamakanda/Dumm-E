"""Turning a chosen worker interval into whatever each scheduler actually understands.

Kept as pure functions with no I/O: the Windows backend wants ``schtasks /SC MINUTE /MO 15``,
the systemd backend wants ``OnCalendar=*-*-* *:00/15:00``, and both must agree on what "15
minutes" means. One module owning that translation keeps the two backends from drifting.
"""
from __future__ import annotations

from config import WORKER_INTERVAL_SLOTS


def normalise(minutes: int) -> int:
    """Snap an arbitrary interval to the nearest allowed slot.

    A hand-edited state file or an old saved value must not produce a schedule the backends
    cannot express, so anything unknown falls back to the nearest legal value.
    """
    try:
        value = int(minutes)
    except (TypeError, ValueError):
        return _closest(WORKER_INTERVAL_SLOTS[-1], WORKER_INTERVAL_SLOTS)
    if value in WORKER_INTERVAL_SLOTS:
        return value
    return _closest(value, WORKER_INTERVAL_SLOTS)


def _closest(value: int, slots: tuple[int, ...]) -> int:
    return min(slots, key=lambda slot: (abs(slot - value), slot))


def label(minutes: int) -> str:
    """``every 15 minutes`` / ``every hour`` / ``every 2 hours`` for the menu and status line."""
    value = normalise(minutes)
    if value < 60:
        unit = "minute" if value == 1 else "minutes"
        return f"every {value} {unit}"
    hours = value // 60
    return f"every hour" if hours == 1 else f"every {hours} hours"


def menu_label(minutes: int) -> str:
    """The picker row: ``15 minutes`` / ``1 hour`` / ``2 hours``."""
    value = normalise(minutes)
    if value < 60:
        return f"{value} minutes"
    hours = value // 60
    return "1 hour" if hours == 1 else f"{hours} hours"


def schtasks_args(minutes: int) -> list[str]:
    """The ``/SC`` + ``/MO`` pair Task Scheduler needs for this interval.

    Task Scheduler has a minute repeat, so sub-hour intervals use it directly; whole hours
    use the hourly schedule with a multiplier, which is how schtasks itself reports them.
    """
    value = normalise(minutes)
    if value < 60:
        return ["/SC", "MINUTE", "/MO", str(value)]
    return ["/SC", "HOURLY", "/MO", str(value // 60)]


def on_calendar(minutes: int) -> str:
    """The systemd ``OnCalendar`` expression equivalent to the same interval.

    ``Persistent=true`` on the timer handles catch-up, so these stay plain repeat rules:
    minutes use a stepped minute field, whole hours a stepped hour field.
    """
    value = normalise(minutes)
    if value < 60:
        return f"*-*-* *:00/{value}:00"
    hours = value // 60
    if hours == 1:
        return "hourly"
    return f"*-*-* 00/{hours}:00:00"


def leading_int(text: str) -> int | None:
    """The first run of digits in ``text``, for parsing schtasks' "0 Hour(s), 15 Minute(s)"."""
    digits = ""
    for char in str(text or ""):
        if char.isdigit():
            digits += char
        elif digits:
            break
    return int(digits) if digits else None
