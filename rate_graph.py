"""Rate-distribution histogram for a converted rate deck.

Pure aggregation over Decimal rate strings: no pandas import and no whole-file DataFrame in
memory. The web layer streams one converted CSV at a time with ``csv.reader``.
"""
from __future__ import annotations

import csv
from decimal import Decimal, InvalidOperation
from pathlib import Path

METRIC_COLUMNS = {
    "inter": ("inter_rate", "Inter rate"),
    "intra": ("intra_rate", "Intra rate"),
    "indeterminate": ("indeterminate_rate", "Indeterminate rate"),
}
DEFAULT_METRIC = "inter"
TARGET_BUCKETS = 12


def parse_metric(value) -> str:
    key = str(value or "").strip().lower()
    return key if key in METRIC_COLUMNS else DEFAULT_METRIC


def _nice_step(low: Decimal, high: Decimal) -> Decimal:
    span = high - low
    if span <= 0:
        return Decimal("1")
    raw = span / Decimal(TARGET_BUCKETS)
    base = Decimal(1).scaleb(raw.adjusted())
    for multiplier in (Decimal("1"), Decimal("2"), Decimal("2.5"), Decimal("5"), Decimal("10")):
        candidate = base * multiplier
        if raw <= candidate:
            return candidate
    return base * Decimal("10")


def _floor_to(value: Decimal, step: Decimal) -> Decimal:
    return (value / step).to_integral_value(rounding="ROUND_FLOOR") * step


def _ceil_to(value: Decimal, step: Decimal) -> Decimal:
    return (value / step).to_integral_value(rounding="ROUND_CEILING") * step


def _places(step: Decimal) -> int:
    return max(4, -step.normalize().as_tuple().exponent)


def _fmt(value: Decimal, places: int) -> str:
    return f"{value:.{places}f}"


def histogram(values: list[Decimal], *, target_buckets: int = TARGET_BUCKETS) -> dict:
    """Build a compact histogram dict from parsed non-negative Decimal rates."""
    if not values:
        return {"count": 0, "buckets": [], "steps": 0, "all_equal": False}
    ordered = sorted(values)
    low, high = ordered[0], ordered[-1]
    count = len(ordered)
    middle = count // 2
    median = (ordered[middle] if count % 2
              else (ordered[middle - 1] + ordered[middle]) / Decimal(2))
    if low == high:
        places = _places(low)
        return {
            "count": count, "min": _fmt(low, places), "max": _fmt(high, places),
            "median": _fmt(median, places), "step": _fmt(Decimal(0), places),
            "all_equal": True, "raw_min": low, "raw_max": high,
            "buckets": [{
                "low": _fmt(low, places), "high": _fmt(high, places),
                "label": _fmt(low, places), "count": count, "pct": 100.0,
                "last": True,
            }],
        }
    step = _nice_step(low, high)
    start = _floor_to(low, step)
    end = _ceil_to(high, step)
    places = _places(step)
    # A boundary exactly on max is represented by its own upper edge; otherwise the final band
    # reaches past the maximum. Bands are [low, high), except the last which includes its high.
    number = int((end - start) / step)
    if number <= 0:
        number = 1
    buckets = []
    for index in range(number):
        band_low = start + step * index
        band_high = band_low + step
        if index == number - 1:
            bucket_count = sum(1 for value in ordered if band_low <= value <= band_high)
        else:
            bucket_count = sum(1 for value in ordered if band_low <= value < band_high)
        last = index == number - 1
        low_text = _fmt(band_low, places)
        high_text = _fmt(band_high, places)
        buckets.append({
            "low": low_text, "high": high_text,
            "label": low_text if low == high else (
                f"{low_text} – {high_text}" + (" (inclusive)" if last else "")),
            "count": bucket_count,
            "pct": round(100.0 * bucket_count / count, 1) if count else 0.0,
            "last": last,
            "index": index,
        })
    return {
        "count": count, "min": _fmt(low, places), "max": _fmt(high, places),
        "median": _fmt(median, places), "step": _fmt(step, places),
        "all_equal": False, "raw_min": low, "raw_max": high,
        "buckets": buckets,
    }


def compute_file(path: str | Path, metric: str = DEFAULT_METRIC) -> dict:
    """Stream one converted CSV and return its histogram plus invalid-row count."""
    metric_key = parse_metric(metric)
    column_name, label = METRIC_COLUMNS[metric_key]
    values: list[Decimal] = []
    invalid = 0
    try:
        with Path(path).open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.reader(handle)
            try:
                header = [str(item).strip() for item in next(reader)]
            except StopIteration:
                return {"metric": metric_key, "metric_label": label, "count": 0,
                        "invalid": 0, "buckets": [], "error": "converted deck is empty"}
            try:
                index = header.index(column_name)
            except ValueError:
                return {"metric": metric_key, "metric_label": label, "count": 0,
                        "invalid": 0, "buckets": [],
                        "error": f"column '{column_name}' is missing from the converted deck"}
            for row in reader:
                if len(row) <= index:
                    invalid += 1
                    continue
                text = str(row[index]).strip()
                if not text:
                    invalid += 1
                    continue
                try:
                    value = Decimal(text)
                except InvalidOperation:
                    invalid += 1
                    continue
                if not value.is_finite() or value < 0:
                    invalid += 1
                    continue
                values.append(value)
    except OSError as exc:
        return {"metric": metric_key, "metric_label": label, "count": 0, "invalid": 0,
                "buckets": [], "error": f"could not read converted deck: {exc}"}
    result = histogram(values)
    result.update({"metric": metric_key, "metric_label": label, "invalid": invalid,
                   "error": None})
    return result
