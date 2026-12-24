"""Validation checks for a converted template deck (AGENTS.md section 6).

Errors block the upload; warnings are reported to the human. Checks are vectorised so they stay
fast on full decks (~240k rows).
"""
from __future__ import annotations

import datetime as _dt
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

import numpy as np
import pandas as pd

import config
import prefixes
from mapper import TEMPLATE_COLUMNS

RATE_COLUMNS = ("inter_rate", "intra_rate", "indeterminate_rate")
REQUIRED_COLUMNS = ("prefix", "inter_rate", "intra_rate")
INT_COLUMNS = ("init_duration", "increment")
# A cell that starts with one of these is run as a formula by a spreadsheet. Genuine numbers
# (including negatives and a leading +) are exempt because Decimal parses them.
FORMULA_PREFIXES = ("=", "+", "-", "@")

def format_rows(rows: list[int], limit: int = 10) -> str:
    """Format up to ``limit`` 0-based row indices as ``'(rows 0, 1, ...)'``, or ``''``."""
    if not rows:
        return ""
    shown = ", ".join(str(r) for r in rows[:limit])
    more = ", ..." if len(rows) > limit else ""
    return f"(rows {shown}{more})"


@dataclass
class Issue:
    level: str  # "error" | "warn"
    code: str
    message: str
    rows: list[int] = field(default_factory=list)

    def __str__(self) -> str:
        formatted = format_rows(self.rows)
        where = f" {formatted}" if formatted else ""
        return f"[{self.level}] {self.code}: {self.message}{where}"

def _rows(mask) -> list[int]:
    values = mask.to_numpy() if hasattr(mask, "to_numpy") else np.asarray(mask)
    return np.flatnonzero(values).tolist()

def _text(series: pd.Series) -> pd.Series:
    return series.astype("string").fillna("").str.strip()

def _rate(text: object) -> Decimal | None:
    try:
        return Decimal(str(text).strip())
    except (InvalidOperation, ValueError):
        return None

def _is_rate(text: object) -> bool:
    value = _rate(text)
    return value is not None and value.is_finite() and value >= 0

def _is_positive_int(text: object) -> bool:
    raw = str(text).strip()
    if not (raw.isascii() and raw.isdigit()):
        return False                                   # rejects '+12', '1_0', non-ASCII digits
    return 0 < int(raw) <= 86400

def _is_whole_number(text: object) -> bool:
    raw = str(text).strip()
    return raw.isascii() and raw.isdigit() and int(raw) <= 86400

def _parses_date(text: object) -> bool:
    try:
        _dt.datetime.strptime(str(text).strip(), config.EFFECTIVE_DATE_FORMAT)
        return True
    except ValueError:
        return False

def has_errors(issues: list[Issue]) -> bool:
    return any(issue.level == "error" for issue in issues)

def validate(df: pd.DataFrame) -> list[Issue]:
    """Run every check in order; errors block the upload, warnings are reported."""
    issues: list[Issue] = []

    if not _check_shape(df, issues):
        return issues

    _check_prefixes(df, issues)
    _check_rates(df, issues)
    _check_high_rate(df, issues)
    _check_int_fields(df, issues)
    _check_connect_fee(df, issues)
    _check_grace_time(df, issues)
    _check_formula_injection(df, issues)
    _check_effective_date(df, issues)
    return issues


# --------------------------------------------------------------------------- #
# one function per check, each appending to ``issues``                         #
# --------------------------------------------------------------------------- #
def _check_shape(df: pd.DataFrame, issues: list[Issue]) -> bool:
    """Header, required columns and at least one row. False means stop checking."""
    if list(df.columns) != TEMPLATE_COLUMNS:
        issues.append(Issue("error", "header_mismatch",
                            f"output header must be exactly {TEMPLATE_COLUMNS}"))

    missing = [c for c in REQUIRED_COLUMNS if c not in df.columns]
    if missing:
        issues.append(Issue("error", "missing_columns", f"missing required columns: {missing}"))
        return False

    if len(df) == 0:
        issues.append(Issue("error", "empty_deck", "the deck has no data rows"))
        return False
    return True


def _check_prefixes(df: pd.DataFrame, issues: list[Issue]) -> None:
    prefix = _text(df["prefix"])
    is_digits = prefix.str.fullmatch(r"[0-9]+").fillna(False).astype(bool)
    is_npanxx = prefix.str.fullmatch(r"1[0-9]{6}").fillna(False).astype(bool)
    bad_digits = _rows(~is_digits)
    unusual = is_digits & ~is_npanxx
    unusual_length = _rows(unusual)
    if bad_digits:
        issues.append(Issue("error", "bad_prefix", "prefix must be digits only", bad_digits))
    if unusual_length:
        # Name the scale and show real values. "not 7 digits" alone left the human to guess
        # whether one row or ten thousand were wrong, and which shapes they were.
        examples = ", ".join(
            "-".join(part for part in (
                prefixes.split_prefix(value)["country_code"],
                prefixes.split_prefix(value)["npa"],
                prefixes.split_prefix(value)["nxx"]) if part)
            for value in pd.unique(prefix[unusual])[:3])
        issues.append(Issue(
            "warn", "prefix_length",
            f"{len(unusual_length):,} of {len(prefix):,} prefixes do not match "
            f"Country Code + NPA (3 digits) + NXX (3 digits) after country-code "
            f"normalization (e.g. {examples}) - these upload as-is, so confirm the switch "
            f"accepts them",
            unusual_length))

    duplicates = prefix.duplicated(keep=False)
    if bool(duplicates.any()):
        issues.append(Issue("error", "duplicate_prefix",
                            f"duplicate prefixes: {sorted(set(prefix[duplicates]))[:10]}",
                            _rows(duplicates)))


def _check_rates(df: pd.DataFrame, issues: list[Issue]) -> None:
    for column in RATE_COLUMNS:
        if column not in df.columns:
            continue
        values = _text(df[column])
        empty = values.eq("")
        bad_values = {value for value in pd.unique(values) if value != "" and not _is_rate(value)}
        if bool(empty.any()):
            issues.append(Issue("error", "empty_rate", f"{column} is empty", _rows(empty)))
        if bad_values:
            issues.append(Issue("error", "bad_rate", f"{column} must be a number >= 0",
                                _rows(values.isin(bad_values))))


def _check_high_rate(df: pd.DataFrame, issues: list[Issue]) -> None:
    """Warn on a per-minute rate above ``MAX_RATE_WARN`` - usually a typo or the wrong file."""
    threshold = Decimal(str(config.MAX_RATE_WARN))
    for column in RATE_COLUMNS:
        if column not in df.columns:
            continue
        values = _text(df[column])
        high = {value for value in pd.unique(values)
                if (rate := _rate(value)) is not None
                and rate.is_finite() and rate > threshold}
        if high:
            examples = ", ".join(sorted(high)[:3])
            issues.append(Issue(
                "warn", "high_rate",
                f"{column} exceeds {format(threshold, 'f')}/min (e.g. {examples}) - "
                f"usually a typo or the wrong file",
                _rows(values.isin(high))))


def _check_int_fields(df: pd.DataFrame, issues: list[Issue]) -> None:
    for column in INT_COLUMNS:
        if column not in df.columns:
            continue
        values = _text(df[column])
        bad_values = {value for value in pd.unique(values) if not _is_positive_int(value)}
        if bad_values:
            issues.append(Issue("error", "bad_int_field",
                                f"{column} must be a positive integer",
                                _rows(values.isin(bad_values))))


def _check_connect_fee(df: pd.DataFrame, issues: list[Issue]) -> None:
    if "connect_fee" not in df.columns:
        return
    values = _text(df["connect_fee"])
    bad_values = {value for value in pd.unique(values) if value != "" and not _is_rate(value)}
    if bad_values:
        issues.append(Issue("error", "bad_connect_fee",
                            "connect_fee must be a number >= 0",
                            _rows(values.isin(bad_values))))


def _check_grace_time(df: pd.DataFrame, issues: list[Issue]) -> None:
    if "grace_time" not in df.columns:
        return
    values = _text(df["grace_time"])
    bad_values = {value for value in pd.unique(values)
                  if value != "" and not _is_whole_number(value)}
    if bad_values:
        issues.append(Issue("error", "bad_grace_time",
                            "grace_time must be blank or a whole number of seconds",
                            _rows(values.isin(bad_values))))


def _check_formula_injection(df: pd.DataFrame, issues: list[Issue]) -> None:
    """Reject cells a spreadsheet would execute as a formula (= + - @ that are not numbers)."""
    bad_rows: list[int] = []
    examples: list[str] = []
    for column in df.columns:
        values = _text(df[column])
        starts = values.str.startswith(FORMULA_PREFIXES).fillna(False).to_numpy()
        for position in np.flatnonzero(starts):
            text = str(values.iloc[position])
            if _rate(text) is not None:
                continue                       # -0.001 / +0.001 are numbers, not formulas
            bad_rows.append(int(position))
            if len(examples) < 3 and text not in examples:
                examples.append(text)
    if bad_rows:
        issues.append(Issue(
            "error", "formula_injection",
            f"cell(s) start with a spreadsheet formula character (= + - @) and are not "
            f"numbers (e.g. {', '.join(examples)})",
            bad_rows))


def _check_effective_date(df: pd.DataFrame, issues: list[Issue]) -> None:
    if "effective_date" not in df.columns:
        return
    values = _text(df["effective_date"])
    empty = values.eq("")
    if bool(empty.all()):
        issues.append(Issue("warn", "missing_effective_date",
                            "no effective date in the deck - set one before uploading"))
    elif bool(empty.any()):
        issues.append(Issue(
            "warn", "partial_effective_date",
            "some rows have no effective date - the resolved date will be stamped onto every row",
            _rows(empty)))
    bad_values = {value for value in pd.unique(values) if value and not _parses_date(value)}
    if bad_values:
        issues.append(Issue("error", "bad_effective_date",
                            f"effective_date must match {config.EFFECTIVE_DATE_FORMAT}",
                            _rows(values.isin(bad_values))))

    today = _dt.date.today()
    past_values: set[str] = set()
    for value in pd.unique(values):
        if not value:
            continue
        try:
            day = _dt.datetime.strptime(value, config.EFFECTIVE_DATE_FORMAT).date()
        except ValueError:
            continue
        if day < today:
            past_values.add(value)
    if past_values:
        example = sorted(past_values)[0]
        issues.append(Issue(
            "warn", "past_effective_date",
            f"effective date is in the past (e.g. {example}) - the deck may never take effect",
            _rows(values.isin(past_values))))

