"""Offline conversion pipeline: messy carrier file(s) -> validated template deck(s).

No network here. The CLI (``dumm_e.py``) supplies an ``ask`` callback for the human decisions the
workflow requires (billing cycle, effective date, merge), so this module stays unit-testable.
"""
from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass
from pathlib import Path

import pandas as pd

import config
from cleaner import read_clean
from mapper import (
    DATE_FORMATS,
    TEMPLATE_COLUMNS,
    missing_required_columns,
    resolve_columns,
    to_template,
)
from validator import Issue, has_errors, validate

INPUT_SUFFIXES = (".csv", ".xlsx", ".xls", ".zip")


class UnknownLayout(ValueError):
    """The file's columns cannot be mapped onto the template."""


class MissingInput(ValueError):
    """A human decision is needed but no interactive prompt is available."""


@dataclass
class Conversion:
    """Everything the CLI needs to describe and publish a converted deck."""

    written_paths: list[Path]
    issues: list[Issue]
    rows: int
    merged: bool
    effective_date: str | None


def build_deck_name(trunk_name: str, effective_date: str | None) -> str | None:
    """``[Carrier] [Trunk] MM/DD/YYYY`` from the effective date, or ``None`` without one.

    A trailing ``TRUNK`` word is stripped, so ``BTCL TNT TRUNK`` becomes ``BTCL TNT``.
    """
    if not effective_date:
        return None
    day = _to_date(str(effective_date).strip())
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
    columns = resolve_columns(list(frame.columns))
    for canonical in ("init_duration", "increment"):
        index = columns.get(canonical)
        if index is None:
            return True
        values = frame.iloc[:, index].astype("string").fillna("").str.strip()
        if bool(values.eq("").any()):
            return True
    return False


def convert_files(
    paths,
    *,
    billing_cycle=None,
    ask=None,
    merge: bool | None = None,
    effective_date: str | None = None,
    out_dir=None,
) -> Conversion:
    """Convert one or more carrier files into the template and write the result(s)."""
    paths = [Path(p) for p in (paths or [])]
    if not paths:
        raise ValueError("no input files given")

    raw_frames = [_read_one(path) for path in paths]

    trunk_config: dict = {}
    if any(needs_billing_cycle(frame) for frame in raw_frames):
        cycle = billing_cycle if billing_cycle is not None else _ask_required(
            ask, "billing cycle (e.g. 12/6)")
        init, increment = parse_billing_cycle(cycle)
        trunk_config = {"default_init_duration": init, "default_increment": increment}

    frames = [to_template(frame, trunk_config) for frame in raw_frames]

    merged = False
    if len(frames) > 1:
        choice = merge
        if choice is None:
            answer = _ask_required(ask, f"merge {len(frames)} files into one CSV? [y/N]")
            choice = str(answer).strip().lower() in ("y", "yes")
        if choice:
            frames = [pd.concat(frames, ignore_index=True)]
            merged = True

    issues = _validate_all(frames)
    if has_errors(issues):
        return Conversion(written_paths=[], issues=issues, rows=_count(frames),
                          merged=merged, effective_date=None)

    resolved = _resolve_effective_date(frames, effective_date, ask)
    for frame in frames:
        frame.loc[:, "effective_date"] = resolved

    issues = _validate_all(frames)
    written = _write(frames, paths, merged, out_dir)
    return Conversion(written_paths=written, issues=issues, rows=_count(frames),
                      merged=merged, effective_date=resolved)


# --------------------------------------------------------------------------- #
# helpers                                                                      #
# --------------------------------------------------------------------------- #
def _read_one(path: Path) -> pd.DataFrame:
    if path.suffix.lower() not in INPUT_SUFFIXES:
        raise ValueError(f"{path.name}: unsupported file type (use CSV, XLSX or ZIP)")
    frame = read_clean(path)
    missing = missing_required_columns(list(frame.columns))
    if missing:
        raise UnknownLayout(
            f"{path.name}: cannot map columns {missing} - the layout is unknown")
    return frame


def _ask_required(ask, question: str) -> str:
    if ask is None:
        raise MissingInput(f"{question} - pass the matching flag when running non-interactively")
    return ask(question)


def _count(frames: list[pd.DataFrame]) -> int:
    return sum(len(frame) for frame in frames)


def _validate_all(frames: list[pd.DataFrame]) -> list[Issue]:
    issues: list[Issue] = []
    for frame in frames:
        issues.extend(validate(frame))
    return issues


def _resolve_effective_date(frames, effective_date: str | None, ask) -> str:
    if effective_date:
        return _parse_effective(effective_date)
    for frame in frames:
        if "effective_date" in frame.columns:
            for value in frame["effective_date"]:
                text = str(value).strip()
                if text:
                    return text
    return _parse_effective(_ask_required(ask, "effective date (MM/DD/YYYY)"))


def _parse_effective(text) -> str:
    day = _to_date(str(text).strip())
    if day is None:
        raise ValueError(f"effective date must be a date like 11/14/2026 (got {text!r})")
    return day.strftime(config.EFFECTIVE_DATE_FORMAT)


def _to_date(text: str) -> dt.date | None:
    for fmt in DATE_FORMATS:
        try:
            return dt.datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _write(frames, sources: list[Path], merged: bool, out_dir) -> list[Path]:
    target = Path(out_dir) if out_dir else config.CONVERTED_DIR
    target.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for i, frame in enumerate(frames):
        if merged:
            name = f"{sources[0].stem}_merged.converted.csv"
        else:
            name = f"{sources[i].stem}.converted.csv"
        dest = target / name
        frame.to_csv(dest, index=False, encoding="utf-8", columns=TEMPLATE_COLUMNS)
        written.append(dest)
    return written
