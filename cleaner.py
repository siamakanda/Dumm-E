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
from typing import Callable

import pandas as pd

from domain import UnknownLayout
from ui import console

log = logging.getLogger(__name__)

# ``(what, candidates) -> chosen``: settles an ambiguous zip member or workbook sheet. Supplied by
# the caller so this module never imports prompting, and stays unit-testable without a terminal.
Chooser = Callable[[str, list[str]], str]

# Legacy .xls is deliberately absent: openpyxl cannot read it, xlrd is not a dependency, and the
# formats we actually receive are CSV, XLSX and ZIP. Claiming support we cannot deliver is worse
# than an honest "unsupported file type", which is what the caller prints.
ARCHIVE_SUFFIXES = (".csv", ".xlsx")
EXCEL_SUFFIXES = (".xlsx",)

# Excel hands numeric cells back as text; these two shapes must not survive into a deck.
_INTEGER_FLOAT = re.compile(r"-?\d+\.0+")
_EXPONENT = re.compile(r"-?\d+(?:\.\d+)?[eE][+-]?\d+")

# Tokens used to recognise a header row. Needed because Fractel writes its header as a '#' line.
# Matching is on whole tokens, not substrings: "international" is not "inter".
HEADER_TOKENS = (
    "prefix", "dialcode", "dial code", "code", "npanxx", "1npanxx",
    "inter", "interstate", "intra", "intrastate", "indeterminate",
    "destination", "name", "effective", "effectivedateutc",
)
# A real rate-deck header always names the prefix/code or the destination/name. Requiring one of
# these anchors stops prose that happens to contain "interstate" and "effective" being a header.
HEADER_ANCHORS = {"prefix", "dialcode", "code", "npanxx", "1npanxx",
                  "destination", "name"}

# A zip can declare an enormous uncompressed size. Reading it first would be the attack.
MAX_ARCHIVE_BYTES = 250 * 1024 * 1024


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
            value = Decimal(text)
            # 1E-05 is an Excel artefact and safe to expand. A hostile/corrupt 1e9999999 would
            # expand to a giant string, so leave it as text and let the validator flag it.
            if abs(value.as_tuple().exponent) <= 12:
                text = format(value, "f")         # 1E-05 -> 0.00001
        except InvalidOperation:
            pass
    return text


def _decode(raw: bytes) -> str:
    """Best-effort decode of UTF-8/UTF-16 or a legacy single-byte encoding.

    This cannot detect every legacy encoding: cp1252 and latin-1 decode almost any byte string,
    so an unrecognised encoding may still appear as mojibake. It refuses NUL-containing text
    (usually UTF-16/GBK without a BOM) rather than silently accepting it.
    """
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


def _guess_delimiter(text: str) -> str:
    """Pick comma, semicolon or tab, but only when the file is unambiguous about it.

    A candidate must produce at least two fields on every sampled record and a consistent field
    count; the candidate covering the most records wins. Comma remains the tie-breaker, so an
    ordinary CSV is never re-read as something exotic.
    """
    best, best_score = ",", 0
    for candidate in (",", ";", "\t"):
        try:
            reader = csv.reader(io.StringIO(text), delimiter=candidate)
            rows = [row for _, row in zip(range(20), reader) if row]
        except csv.Error:
            continue
        if not rows or any(len(row) < 2 for row in rows):
            continue
        counts = [len(row) for row in rows]
        common = max(set(counts), key=counts.count)
        score = counts.count(common)
        if score > best_score:
            best, best_score = candidate, score
    return best


def _rows_from_csv(raw: bytes) -> list[list[str]]:
    text = _decode(raw)
    delimiter = _guess_delimiter(text)
    return [[_cell(c) for c in row] for row in csv.reader(io.StringIO(text), delimiter=delimiter)]


def _rows_from_excel(raw: bytes, pick: "Chooser | None" = None) -> list[list[str]]:
    book = pd.read_excel(io.BytesIO(raw), dtype=str, header=None, keep_default_na=False,
                         sheet_name=None)
    if isinstance(book, dict):                      # one frame per sheet
        sheets = [(name, frame) for name, frame in book.items() if len(frame.index)]
        if not sheets:
            return []
        if len(sheets) > 1:
            chosen = _choose("sheet", [name for name, _ in sheets], pick)
            return [[_cell(c) for c in row]
                    for row in book[chosen].itertuples(index=False, name=None)]
        frame = sheets[0][1]
    else:
        frame = book
    return [[_cell(c) for c in row] for row in frame.itertuples(index=False, name=None)]


def _rows_from_bytes(raw: bytes, name: str,
                     pick: "Chooser | None" = None) -> list[list[str]]:
    if name.lower().endswith(EXCEL_SUFFIXES):
        # An xlsx is a zip container. Check the magic first so a text file called .xlsx gives
        # the human a clear message instead of a raw pandas/openpyxl exception.
        if not raw.startswith(b"PK"):
            raise ValueError(f"{name}: not a valid xlsx file (expected a zip archive)")
        try:
            return _rows_from_excel(raw, pick)
        except UnknownLayout:
            raise
        except (zipfile.BadZipFile, OSError, ValueError) as exc:
            raise ValueError(f"{name}: not a valid xlsx file") from exc
    return _rows_from_csv(raw)


def _is_usable_zip_member(name: str) -> bool:
    path = Path(name)
    if name.endswith("/") or "__MACOSX" in path.parts or path.name.startswith("._"):
        return False
    return path.suffix.lower() in ARCHIVE_SUFFIXES


def _rows_from_zip(path: Path, pick: "Chooser | None" = None) -> list[list[str]]:
    """Return the rows of the CSV/XLSX member inside a zip, asking when there is more than one."""
    try:
        with zipfile.ZipFile(path) as zf:
            members = [m for m in zf.namelist() if _is_usable_zip_member(m)]
            if not members:
                raise ValueError(f"{path.name}: no CSV/XLSX file found inside the zip")
            total = sum(zf.getinfo(member).file_size for member in members)
            if total > MAX_ARCHIVE_BYTES:
                raise ValueError(
                    f"{path.name}: archive expands to {total:,} bytes, above the "
                    f"{MAX_ARCHIVE_BYTES:,}-byte limit")
            chosen = members[0] if len(members) == 1 else _choose("file in the zip", members, pick)
            return _rows_from_bytes(zf.read(chosen), chosen, pick)
    except zipfile.BadZipFile as exc:
        raise ValueError(f"{path.name}: not a valid zip file") from exc
    except OSError as exc:
        raise ValueError(f"{path.name}: cannot read zip file: {exc}") from exc


def _choose(what: str, candidates: list[str], pick: "Chooser | None") -> str:
    """Settle an ambiguity: ask the human, or stop rather than guess.

    A zip with several CSVs, or a workbook with several sheets, has no answer the file itself can
    give. AGENTS.md section 2 says stop and show the human, so a headless run raises with every
    candidate named instead of picking the first and uploading it to live billing infrastructure.
    """
    if pick is None:
        listed = ", ".join(candidates)
        raise UnknownLayout(
            f"more than one {what} to read ({listed}) - "
            f"choose one, or run interactively to be asked")
    chosen = str(pick(what, candidates)).strip()
    if chosen not in candidates:
        raise UnknownLayout(
            f"{chosen!r} is not one of the {what}s found ({', '.join(candidates)})")
    return chosen


def _looks_like_header(fields: list[str]) -> bool:
    """True for a real header row, not a comment that happens to contain header-ish words."""
    if len(fields) < 2:
        return False
    tokens = {
        token
        for field in fields
        for token in re.split(r"[^a-z0-9]+", str(field).lower())
        if token
    }
    if not (tokens & HEADER_ANCHORS):
        return False
    return sum(token in tokens for token in HEADER_TOKENS) >= 2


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


def read_clean(path: str | Path, *, pick: "Chooser | None" = None) -> pd.DataFrame:
    """Read a carrier rate file into a DataFrame of trimmed strings, with no blank rows.

    ``pick`` settles an ambiguity (several CSVs in a zip, several sheets in a workbook) by asking
    the human. Without it such a file raises ``UnknownLayout`` naming the candidates, rather than
    guessing one and uploading it to the switch.
    """
    path = Path(path)
    if path.suffix.lower() == ".zip":
        rows = _rows_from_zip(path, pick)
    else:
        try:
            raw = path.read_bytes()
        except OSError as exc:
            raise ValueError(f"{path.name}: cannot read file: {exc}") from exc
        rows = _rows_from_bytes(raw, path.name, pick)
    header, data = _split_header_and_rows(rows)
    return pd.DataFrame(data, columns=header, dtype=str)
