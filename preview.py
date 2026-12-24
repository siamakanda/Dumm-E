"""Paginated CSV preview reader (streamed; never loads a whole deck into memory)."""
from __future__ import annotations

import csv
import math
from pathlib import Path

import prefixes

PAGE_SIZE_OPTIONS = (30, 50, 100)
DEFAULT_PAGE_SIZE = 30
MAX_PAGE_SIZE = 100


def parse_page_size(value) -> int:
    """Normalize a requested rows-per-page value to 30/50/100 (default 30)."""
    try:
        size = int(str(value or "").strip())
    except (TypeError, ValueError):
        return DEFAULT_PAGE_SIZE
    if size <= 0:
        return DEFAULT_PAGE_SIZE
    for option in PAGE_SIZE_OPTIONS:
        if size <= option:
            return option
    return MAX_PAGE_SIZE


def _filter_parts(*values):
    result = []
    for value in values:
        text = str(value or "").strip()
        result.append(text or None)
    return tuple(result)


def _row_matches(row, prefix_index: int, *, prefix_q=None, npa=None, nxx=None) -> bool:
    if prefix_index >= len(row):
        return not (prefix_q or npa or nxx)
    raw = str(row[prefix_index] or "").strip()
    parts = prefixes.split_prefix(raw)
    if prefix_q:
        digits = "".join(ch for ch in str(prefix_q) if ch.isdigit())
        if not digits or digits not in raw:
            return False
    if npa and parts["npa"] != npa:
        return False
    if nxx and raw[-3:] != nxx:
        return False
    return True


def read_page(path, *, page: int = 1, page_size: int = DEFAULT_PAGE_SIZE,
              total_hint: int | None = None, q: str | None = None,
              npa: str | None = None, nxx: str | None = None) -> dict:
    """Return ``columns``, the requested ``rows`` slice, ``total`` and paging info."""
    page = max(1, int(page or 1))
    page_size = min(MAX_PAGE_SIZE, max(1, int(page_size or DEFAULT_PAGE_SIZE)))
    prefix_q, npa, nxx = _filter_parts(q, npa, nxx)
    filtered = bool(prefix_q or npa or nxx)
    start = (page - 1) * page_size
    end = start + page_size
    columns: list[str] = []
    rows: list[tuple[str, ...]] = []
    total: int | None = None
    with open(Path(path), encoding="utf-8", newline="") as handle:
        reader = csv.reader(handle)
        try:
            columns = next(reader)
        except StopIteration:
            return {"columns": [], "rows": [], "total": 0, "page": page,
                    "page_size": page_size, "pages": 1, "start": 0,
                    "q": prefix_q or "", "npa": npa or "", "nxx": nxx or ""}
        prefix_index = columns.index("prefix") if "prefix" in columns else -1
        if filtered:
            matched = 0
            for row in reader:
                if not _row_matches(row, prefix_index, prefix_q=prefix_q,
                                    npa=npa, nxx=nxx):
                    continue
                if start <= matched < end:
                    rows.append(tuple(row))
                matched += 1
            total = matched
        else:
            index = 0
            for row in reader:
                if start <= index < end:
                    rows.append(tuple(row))
                index += 1
                if total_hint is not None and index >= end:
                    break
            if total_hint is not None and index >= end:
                total = int(total_hint)
            else:
                total = index
    pages = max(1, math.ceil(total / page_size)) if total else 1
    return {"columns": columns, "rows": rows, "total": total, "page": page,
            "page_size": page_size, "pages": pages, "start": start,
            "q": prefix_q or "", "npa": npa or "", "nxx": nxx or ""}


def read_selected_rows(path, row_indexes, *, limit: int | None = None) -> dict:
    """Read only selected 0-based data-row indexes from a CSV in one streaming pass."""
    wanted = sorted({int(index) for index in row_indexes if int(index) >= 0})
    if not wanted:
        return {"columns": [], "rows": []}
    if limit is not None:
        wanted = wanted[:max(0, int(limit))]
    wanted_set = set(wanted)
    last = wanted[-1]
    columns: list[str] = []
    found: dict[int, tuple[str, ...]] = {}
    with open(Path(path), encoding="utf-8", newline="") as handle:
        reader = csv.reader(handle)
        try:
            columns = next(reader)
        except StopIteration:
            return {"columns": [], "rows": []}
        for index, row in enumerate(reader):
            if index in wanted_set:
                found[index] = tuple(row)
            if index >= last:
                break
    return {"columns": columns,
            "rows": [(index, found[index]) for index in wanted if index in found]}
