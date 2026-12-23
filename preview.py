"""Paginated CSV preview reader (streamed; never loads a whole deck into memory)."""
from __future__ import annotations

import csv
import math
from pathlib import Path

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


def read_page(path, *, page: int = 1, page_size: int = DEFAULT_PAGE_SIZE,
              total_hint: int | None = None) -> dict:
    """Return ``columns``, the requested ``rows`` slice, ``total`` and paging info."""
    page = max(1, int(page or 1))
    page_size = min(MAX_PAGE_SIZE, max(1, int(page_size or DEFAULT_PAGE_SIZE)))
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
                    "page_size": page_size, "pages": 1, "start": 0}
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
            "page_size": page_size, "pages": pages, "start": start}
