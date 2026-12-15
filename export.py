"""Export the run log (assignments + deck responses) as CSV (PROJECT_PLAN §4.1).

Read-only on the data directory, writes only into the chosen export folder. Cells that a
spreadsheet would run as a formula are prefixed with ``'`` so an exported carrier name cannot
execute anything.
"""
from __future__ import annotations

import csv
from decimal import Decimal, InvalidOperation
from pathlib import Path

import assignments
import config
from panel import deck_records

ASSIGNMENT_COLUMNS = (
    "id", "deck_id", "deck_name", "trunk_id", "trunk_name", "run_at", "status", "attempts",
    "last_error", "previous_deck_id", "previous_captured", "rolled_back_at", "created_at",
    "updated_at",
)
DECK_COLUMNS = ("id", "name", "lrn_billing", "reload_pushed", "created_at")
_FORMULA_PREFIXES = ("=", "+", "-", "@")


def export_run_log(out_dir: str | Path | None = None) -> list[Path]:
    """Write ``assignments.csv`` and ``deck_responses.csv``; return the paths written."""
    target = Path(out_dir) if out_dir else Path(config.EXPORTS_DIR)
    target.mkdir(parents=True, exist_ok=True)
    written = [target / "assignments.csv", target / "deck_responses.csv"]
    _write(written[0], ASSIGNMENT_COLUMNS, assignments.list_all())
    _write(written[1], DECK_COLUMNS, deck_records())
    return written


def _write(path: Path, columns: tuple[str, ...], rows) -> None:
    with open(path, "w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, extrasaction="ignore", restval="")
        writer.writeheader()
        for row in rows:
            writer.writerow({column: _safe_cell(row.get(column)) for column in columns})


def _safe_cell(value) -> str:
    """Text for one CSV cell, quoting anything a spreadsheet would treat as a formula."""
    if value is None:
        return ""
    text = str(value)
    if text[:1] in _FORMULA_PREFIXES:
        try:
            Decimal(text)
        except (InvalidOperation, ValueError):
            return "'" + text
    return text
