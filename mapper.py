"""Map a cleaned carrier rate file onto our fixed output template (AGENTS.md sections 3 and 4).

Rates are copied through as exact strings; ``Decimal`` is used only to compare inter vs intra
when the carrier gives no indeterminate rate. All operations are vectorised so full decks
(hundreds of thousands of rows) convert in a couple of seconds.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Iterable, Mapping

import numpy as np
import pandas as pd

import config
from dates import format_carrier_date

TEMPLATE_COLUMNS = [
    "prefix", "destination", "inter_rate", "intra_rate", "indeterminate_rate",
    "connect_fee", "init_duration", "increment", "grace_time", "effective_date",
]

# Canonical column -> header names (normalised: lowercase, single spaces) seen in carrier files.
BUILTIN_ALIASES: dict[str, list[str]] = {
    "prefix": ["prefix", "dialcode", "dial code", "code", "1npanxx", "npanxx", "dial_code"],
    "destination": ["destination", "name", "dest", "description"],
    "inter_rate": ["inter rate", "interstate rate", "interstate", "rate (inter)", "inter"],
    "intra_rate": ["intra rate", "intrastate rate", "intrastate", "rate (intra)", "intra"],
    "indeterminate_rate": ["indeterminate rate", "indeterminate"],
    "connect_fee": ["connect fee", "connect"],
    "init_duration": ["init duration", "min dur", "min duration", "initial duration"],
    "increment": ["increment", "inc dur", "inc duration"],
    "grace_time": ["grace time", "grace"],
    "effective_date": ["effective date", "effectivedateutc", "effective"],
}

def _norm(name: object) -> str:
    text = str(name).replace("\ufeff", "").replace("_", " ")
    return " ".join(text.strip().lower().split())

def _decimal(text: str) -> Decimal | None:
    try:
        return Decimal(str(text).strip())
    except (InvalidOperation, ValueError):
        return None

def parse_effective_date(text: str) -> str:
    """Format a carrier date using EFFECTIVE_DATE_FORMAT, or pass it through untouched."""
    return format_carrier_date(text)

def normalize_prefix(series: pd.Series, country_code: str = config.COUNTRY_CODE,
                     bare_length: int | None = None) -> pd.Series:
    """Prepend the USA country code to every digit prefix that does not already have it.

    ``201555`` becomes ``1201555`` and any other digit string without the leading ``1`` gets
    the same treatment. Non-digit values are left untouched so validation reports them.
    """
    text = series.astype("string").fillna("").str.strip()
    digit = text.str.fullmatch(r"[0-9]+").fillna(False).astype(bool)
    has_cc = text.str.startswith(country_code).fillna(False).astype(bool)
    return text.mask(digit & ~has_cc, country_code + text)


def resolve_columns(
    headers: Iterable[str], extra_aliases: Mapping[str, Iterable[str]] | None = None
) -> dict[str, int]:
    """Return {canonical_name: column_index} using built-in aliases plus any overrides."""
    aliases = {key: [_norm(n) for n in names] for key, names in BUILTIN_ALIASES.items()}
    for key, names in (extra_aliases or {}).items():
        aliases.setdefault(key, [])
        aliases[key] += [_norm(n) for n in names]

    normalised = {i: _norm(h) for i, h in enumerate(headers)}
    resolved: dict[str, int] = {}
    used: set[int] = set()
    for canonical, names in aliases.items():
        for index, header in normalised.items():
            if header in names and index not in used:
                resolved[canonical] = index
                used.add(index)
                break
    return resolved

LAYOUT_REQUIRED = ("prefix", "inter_rate", "intra_rate")


def missing_required_columns(headers, extra_aliases: Mapping[str, Iterable[str]] | None = None) -> list[str]:
    """Canonical columns the mapper cannot resolve from these headers (unknown layout)."""
    resolved = resolve_columns(headers, extra_aliases)
    return [name for name in LAYOUT_REQUIRED if name not in resolved]

def to_template(df: pd.DataFrame, trunk_config: Mapping | None = None) -> pd.DataFrame:
    """Convert a cleaned carrier frame into the fixed template (all cells strings)."""
    cfg = trunk_config or {}
    column_map = cfg.get("column_map")
    if column_map is not None:
        lookup = {}
        for index, header in enumerate(df.columns):
            lookup.setdefault(_norm(header), index)

        def source(canonical: str) -> pd.Series:
            target = column_map.get(canonical)
            if not target:
                return pd.Series([""] * len(df), index=df.index, dtype="string")
            index = lookup.get(_norm(target))
            if index is None:
                return pd.Series([""] * len(df), index=df.index, dtype="string")
            return df.iloc[:, index].astype("string").fillna("").str.strip()
    else:
        columns = resolve_columns(list(df.columns), cfg.get("header_aliases"))

        def source(canonical: str) -> pd.Series:
            """The named source column as trimmed text, or blanks when the carrier omits it."""
            index = columns.get(canonical)
            if index is None:
                return pd.Series([""] * len(df), index=df.index, dtype="string")
            return df.iloc[:, index].astype("string").fillna("").str.strip()

    transforms = cfg.get("transforms") or {}
    inter = _apply_transforms(source("inter_rate"), transforms)
    intra = _apply_transforms(source("intra_rate"), transforms)
    indet_source = _apply_transforms(source("indeterminate_rate"), transforms)
    indeterminate = _indeterminate_max(inter, intra, indet_source)

    out = pd.DataFrame({
        "prefix": normalize_prefix(source("prefix")),
        "destination": pd.Series(["NANPA"] * len(df), index=df.index, dtype="string"),
        "inter_rate": inter,
        "intra_rate": intra,
        "indeterminate_rate": indeterminate,
        "connect_fee": _default_when_blank(
            _apply_transforms(source("connect_fee"), transforms), "0"),
        "init_duration": _default_when_blank(
            source("init_duration"), cfg.get("default_init_duration") or config.DEFAULT_INIT_DURATION),
        "increment": _default_when_blank(
            source("increment"), cfg.get("default_increment") or config.DEFAULT_INCREMENT),
        "grace_time": source("grace_time"),
        "effective_date": _format_dates(source("effective_date")),
    })
    return out[TEMPLATE_COLUMNS]


def _apply_transforms(series: pd.Series, transforms: Mapping) -> pd.Series:
    """Apply the optional mapping transforms (strip currency, scale rates) to money text."""
    text = series
    if transforms.get("strip_currency"):
        text = text.str.replace(r"[$£€,]", "", regex=True).str.strip()
    scale = transforms.get("rate_scale")
    if scale not in (None, ""):
        factor = _decimal(str(scale))
        if factor is not None:
            def scale_value(value: str) -> str:
                number = _decimal(value)
                if number is None:
                    return value
                return format(number * factor, "f")

            text = text.map(scale_value)
    return text.astype("string")


def _default_when_blank(series: pd.Series, default) -> pd.Series:
    """Carrier value where present, else the business default (as text)."""
    return series.mask(series.eq(""), str(default))


def _indeterminate_max(inter: pd.Series, intra: pd.Series, indeterminate: pd.Series) -> pd.Series:
    """Fill a missing indeterminate rate with MAX(inter, intra), keeping the original text."""
    blank = indeterminate.eq("")
    if not bool(blank.any()):
        return indeterminate

    inter_values, intra_values = inter.to_numpy(), intra.to_numpy()
    filled = indeterminate.to_numpy().copy()
    for i in np.flatnonzero(blank.to_numpy()):
        left, right = inter_values[i], intra_values[i]
        a, b = _decimal(left), _decimal(right)
        if a is not None and b is not None:
            filled[i] = left if a >= b else right
        else:
            filled[i] = left or right
    return pd.Series(filled, index=indeterminate.index, dtype="string")


def _format_dates(series: pd.Series) -> pd.Series:
    """Parse each distinct carrier date once, then map it back onto every row."""
    mapping = {value: parse_effective_date(value) for value in pd.unique(series)}
    return series.map(mapping)
