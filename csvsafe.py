"""Formula-injection guard shared by CSV exports and downloads (PROJECT_PLAN 4.2 #10)."""
from __future__ import annotations

import csv
import io
from decimal import Decimal, InvalidOperation

FORMULA_PREFIXES = ("=", "+", "-", "@")


def safe_cell(value) -> str:
    if value is None:
        return ""
    text = str(value)
    if text[:1] in FORMULA_PREFIXES:
        try:
            Decimal(text)
        except (InvalidOperation, ValueError):
            return "'" + text
    return text


def sanitize_csv_text(text: str) -> str:
    reader = csv.reader(io.StringIO(text))
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    for row in reader:
        writer.writerow([safe_cell(cell) for cell in row])
    return out.getvalue()
