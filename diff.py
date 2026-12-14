"""Compare a converted deck with the deck currently assigned to the trunk (PROJECT_PLAN I4).

Pure and offline: the caller downloads the active deck's rows and names the converted files.
All rate comparisons use ``Decimal``; the original rate text is echoed, never reformatted.
"""
from __future__ import annotations

import csv
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path

import config
from validator import Issue

RATE_COLUMNS = ("inter_rate", "intra_rate", "indeterminate_rate")
MAX_MOVES = 10


@dataclass
class DeckDiff:
    """What changes between the deck on the trunk and the deck about to replace it."""

    active_deck_id: int | None = None
    active_prefixes: int = 0
    new_prefixes: int = 0
    removed_prefixes: int = 0
    changed_prefixes: int = 0
    increased: int = 0
    decreased: int = 0
    prefix_ratio: float = 0.0
    largest_moves: list[tuple[str, str, str, str, str]] = field(default_factory=list)

    @property
    def comparable(self) -> bool:
        """True when there was an active deck to compare against."""
        return self.active_prefixes > 0


def compare_files(paths, active_rows, *, deck_id: int | None) -> DeckDiff:
    """Build the diff from the written converted CSV(s) and the trunk's active-deck rows."""
    new_map = _converted_rates(paths)
    old_map = _active_rates(active_rows)
    shared = new_map.keys() & old_map.keys()

    changed_prefixes = 0
    increased = decreased = 0
    moves: list[tuple[Decimal, tuple[str, str, str, str, str]]] = []
    for prefix in shared:
        moved = False
        for column in RATE_COLUMNS:
            old_text = old_map[prefix].get(column, "")
            new_text = new_map[prefix].get(column, "")
            old_value, new_value = _decimal(old_text), _decimal(new_text)
            if old_value is None or new_value is None or old_value == new_value:
                continue
            moved = True
            delta = new_value - old_value
            if delta > 0:
                increased += 1
            else:
                decreased += 1
            moves.append((abs(delta), (prefix, column, old_text, new_text, _format(delta))))
        if moved:
            changed_prefixes += 1

    moves.sort(key=lambda item: item[0], reverse=True)
    active = len(old_map)
    return DeckDiff(
        active_deck_id=deck_id,
        active_prefixes=active,
        new_prefixes=len(new_map.keys() - old_map.keys()),
        removed_prefixes=len(old_map.keys() - new_map.keys()),
        changed_prefixes=changed_prefixes,
        increased=increased,
        decreased=decreased,
        prefix_ratio=(len(new_map) / active) if active else 0.0,
        largest_moves=[move for _, move in moves[:MAX_MOVES]],
    )


def delta_warning(deck_diff: DeckDiff) -> Issue | None:
    """Warn when the new deck covers too little of the active deck to be a full replacement."""
    if not deck_diff.comparable:
        return None
    if deck_diff.prefix_ratio >= config.PREFIX_COUNT_FULL_WARN:
        return None
    return Issue(
        "warn", "delta_as_full",
        f"the new deck covers only {deck_diff.prefix_ratio:.0%} of deck "
        f"#{deck_diff.active_deck_id}'s {deck_diff.active_prefixes:,} prefixes "
        f"({deck_diff.active_prefixes - deck_diff.new_prefixes:,} would be dropped) - "
        f"if this is a Delta, do not replace the full deck")


def _converted_rates(paths) -> dict[str, dict[str, str]]:
    """Prefix -> rate text from the converted CSV(s) that will actually be uploaded."""
    rates: dict[str, dict[str, str]] = {}
    for path in paths or ():
        with open(Path(path), encoding="utf-8", newline="") as handle:
            for row in csv.DictReader(handle):
                prefix = str(row.get("prefix") or "").strip()
                if prefix:
                    rates[prefix] = {column: str(row.get(column) or "").strip()
                                     for column in RATE_COLUMNS}
    return rates


def _active_rates(active_rows) -> dict[str, dict[str, str]]:
    """Prefix -> rate text from the active deck's rows, as returned by the portal."""
    rates: dict[str, dict[str, str]] = {}
    for row in active_rows or ():
        prefix = str(row.get("prefix") or "").strip()
        if prefix:
            rates[prefix] = {column: str(row.get(column) or "").strip()
                             for column in RATE_COLUMNS}
    return rates


def _decimal(text: object) -> Decimal | None:
    try:
        value = Decimal(str(text).strip())
    except (InvalidOperation, ValueError):
        return None
    return value if value.is_finite() else None


def _format(value: Decimal) -> str:
    return format(value, "f")
