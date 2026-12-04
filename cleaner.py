"""Read messy carrier rate files (CSV / xlsx / zip) into a clean DataFrame of strings.

Everything is kept as text so rates such as ``0.0012`` are never turned into floats.
See AGENTS.md section 4 for the quirks this handles: BOM, ``#`` comment lines (including a
header written as a ``#`` line), fully blank rows and short rows.
"""
from __future__ import annotations

import csv
import io
import logging
import math
import re
import zipfile
from decimal import Decimal, InvalidOperation
from pathlib import Path

import pandas as pd

from ui import console

log = logging.getLogger(__name__)

ARCHIVE_SUFFIXES = (".csv", ".xlsx", ".xls")
EXCEL_SUFFIXES = (".xlsx", ".xls")

# Excel hands numeric cells back as text; these two shapes must not survive into a deck.
_INTEGER_FLOAT = re.compile(r"-?\d+\.0+")
_EXPONENT = re.compile(r"-?\d+(?:\.\d+)?[eE][+-]?\d+")

# Tokens used to recognise a header row. Needed because Fractel writes its header as a '#' line.
HEADER_TOKENS = (
    "prefix", "dialcode", "dial code", "code", "npanxx",
    "inter", "interstate", "intra", "intrastate", "indeterminate",
    "destination", "name", "effective",
)


def _cell(value: object) -> str:
    """Normalise one cell to trimmed text, without inventing decimals that weren't there."""
    if value is None:
        return ""
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return ""
        if value.is_integer():
            return str(int(value))
        text = repr(value)
    else:
        text = str(value)
    text = text.replace("\ufeff", "").strip()
    if _INTEGER_FLOAT.fullmatch(text):
        # "1201200.0" is an Excel artefact of an integer prefix, not a rate
        text = text.split(".", 1)[0]
    elif _EXPONENT.fullmatch(text):
        try:
            text = format(Decimal(text), "f")     # 1E-05 -> 0.00001
        except InvalidOperation:
            pass
    return text


def _decode(raw: bytes) -> str:
    """Decode a CSV byte string, refusing to guess when the result would be mojibake."""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16")
    for encoding in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            text = raw.decode(encoding)
        except UnicodeDecodeError:  # pragma: no cover - latin-1 never fails
            continue
        if "\x00" in text:
            continue                                # UTF-16/GBK would land here
        return text
    raise ValueError("file is not UTF-8/UTF-16/Windows-1252 - check the encoding before uploading")


def _rows_from_csv(raw: bytes) -> list[list[str]]:
    text = _decode(raw)
    return [[_cell(c) for c in row] for row in csv.reader(io.StringIO(text))]


def _rows_from_excel(raw: bytes) -> list[list[str]]:
    book = pd.read_excel(io.BytesIO(raw), dtype=str, header=None, keep_default_na=False,
                         sheet_name=None)
    if isinstance(book, dict):                      # one frame per sheet
        sheets = [(name, frame) for name, frame in book.items() if len(frame.index)]
        if not sheets:
            return []
        if len(sheets) > 1:
            picked = max(sheets, key=lambda item: (len(item[1].index), len(item[1].columns)))[0]
            log.warning("workbook has %d non-empty sheets; reading the largest (%s)",
                        len(sheets), picked)
            console.warn(f"workbook has {len(sheets)} non-empty sheets; reading the largest ({picked})")
        frame = max(sheets, key=lambda item: (len(item[1].index), len(item[1].columns)))[1]
    else:
        frame = book
    return [[_cell(c) for c in row] for row in frame.itertuples(index=False, name=None)]


def _rows_from_bytes(raw: bytes, name: str) -> list[list[str]]:
    if name.lower().endswith(EXCEL_SUFFIXES):
        return _rows_from_excel(raw)
    return _rows_from_csv(raw)


def _is_usable_zip_member(name: str) -> bool:
    path = Path(name)
    if name.endswith("/") or "__MACOSX" in path.parts or path.name.startswith("._"):
        return False
    return path.suffix.lower() in ARCHIVE_SUFFIXES


def _rows_from_zip(path: Path) -> list[list[str]]:
    """Return the rows of the (first) CSV/XLSX member inside a zip."""
    with zipfile.ZipFile(path) as zf:
        members = [m for m in zf.namelist() if _is_usable_zip_member(m)]
        if not members:
            raise ValueError(f"{path.name}: no CSV/XLSX file found inside the zip")
        if len(members) > 1:
            log.warning("%s: %d files in zip, using %s", path.name, len(members), members[0])
            console.warn(f"{path.name}: {len(members)} files in zip, using {members[0]}")
        return _rows_from_bytes(zf.read(members[0]), members[0])


def _looks_like_header(fields: list[str]) -> bool:
    joined = " ".join(f.lower() for f in fields)
    return sum(token in joined for token in HEADER_TOKENS) >= 2


def _split_header_and_rows(rows: list[list[str]]) -> tuple[list[str], list[list[str]]]:
    header: list[str] | None = None
    data: list[list[str]] = []
    for row in rows:
        if not row or all(c == "" for c in row):  # drop fully blank rows
            continue
        if row[0].startswith("#"):
            stripped = list(row)
            stripped[0] = stripped[0].lstrip("#").strip()
            if header is None and _looks_like_header(stripped):
                header = stripped  # a header written as a '#' line (Fractel)
            continue  # otherwise it is just a comment line
        if header is None:
            header = row
            continue
        data.append(row)
    if header is None:
        return [], []
    width = len(header)
    cleaned: list[list[str]] = []
    for index, row in enumerate(data, start=2):
        if len(row) > width:
            extra = row[width:]
            if any(cell != "" for cell in extra):
                # silently dropping the tail is one way a rate disappears
                raise ValueError(
                    f"data row {index} has {len(row)} fields but the header has {width} - "
                    "check the delimiter/quoting in the carrier file")
            row = row[:width]
        cleaned.append(row + [""] * (width - len(row)))
    return header, cleaned


def read_clean(path: str | Path) -> pd.DataFrame:
    """Read a carrier rate file into a DataFrame with trimmed string cells and no blank rows."""
    path = Path(path)
    if path.suffix.lower() == ".zip":
        rows = _rows_from_zip(path)
    else:
        rows = _rows_from_bytes(path.read_bytes(), path.name)
    header, data = _split_header_and_rows(rows)
    return pd.DataFrame(data, columns=header, dtype=str)
