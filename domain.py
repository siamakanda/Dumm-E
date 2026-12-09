"""Domain vocabulary shared by the pipeline, the CLI and the publisher.

Everything here is offline: no network, no prompts, no file writes.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

import config
from dates import to_date

if TYPE_CHECKING:  # keep pandas and the validator out of the runtime import graph
    import pandas as pd
    from validator import Issue


class UnknownLayout(ValueError):
    """The file's columns cannot be mapped onto the template."""


class MissingInput(ValueError):
    """A human decision is needed but no interactive prompt is available."""


class Cancelled(Exception):
    """The human backed out of a prompt - ESC, or choosing Back.

    Deliberately *not* a ``ValueError``: ``MissingInput`` already means "there is nobody to ask",
    and these must never be caught by the same handler. A cancel is a normal way to use a menu,
    so it unwinds to the nearest menu instead of being reported as an error.
    """


@dataclass
class Conversion:
    """Everything the CLI needs to describe and publish a converted deck."""

    written_paths: list[Path] = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)
    rows: int = 0
    merged: bool = False
    effective_date: str | None = None
    # The first few converted rows, as template-ordered tuples, so the run summary can show the
    # human what is actually about to be pushed to the switch instead of a bare row count.
    preview: list[tuple[str, ...]] = field(default_factory=list)


def build_deck_name(trunk_name: str, effective_date: str | None) -> str | None:
    """``[Carrier] [Trunk] MM/DD/YYYY`` from the effective date, or ``None`` without one.

    A trailing ``TRUNK`` word is stripped, so ``BTCL TNT TRUNK`` becomes ``BTCL TNT``.
    """
    if not effective_date:
        return None
    day = to_date(effective_date)
    if day is None:
        return None
    base = re.sub(r"\s*trunk\s*$", "", str(trunk_name).strip(), flags=re.IGNORECASE).strip()
    return f"{base} {day.strftime(config.DECK_NAME_DATE_FORMAT)}"


def parse_billing_cycle(value) -> tuple[int, int]:
    """``"12/6"`` -> ``(12, 6)``; rejects anything that is not two positive integers."""
    if isinstance(value, (tuple, list)) and len(value) == 2:
        init, increment = int(value[0]), int(value[1])
    else:
        match = re.fullmatch(r"\s*(\d+)\s*/\s*(\d+)\s*", str(value))
        if not match:
            raise ValueError(f"billing cycle must look like 12/6 (got {value!r})")
        init, increment = int(match.group(1)), int(match.group(2))
    if init <= 0 or increment <= 0:
        raise ValueError("billing cycle values must be positive integers")
    return init, increment


def needs_billing_cycle(frame: pd.DataFrame) -> bool:
    """True when the file cannot supply both ``init_duration`` and ``increment`` itself."""
    from mapper import resolve_columns       # pandas-backed; load only when converting

    columns = resolve_columns(list(frame.columns))
    for canonical in ("init_duration", "increment"):
        index = columns.get(canonical)
        if index is None:
            return True
        values = frame.iloc[:, index].astype("string").fillna("").str.strip()
        if bool(values.eq("").any()):
            return True
    return False
