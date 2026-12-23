"""Rate-distribution histogram for a converted rate deck.

Pure aggregation over Decimal rate strings: no pandas import and no whole-file DataFrame in
memory. The web layer streams one converted CSV at a time with ``csv.reader``.

Auto band selection focuses detail on the dense part of the rate distribution (up to the 95th
percentile) and groups the long tail into one explicit overflow bar, so a few expensive rates do
not flatten the whole graph into one bucket.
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
MAX_BUCKETS = 14
STEP_OPTIONS = ("auto", "0.0001", "0.0002", "0.00025", "0.0005", "0.001", "0.0015",
                "0.002", "0.0025", "0.003", "0.005", "0.01", "0.02", "0.05", "0.1")
_NICE_MANTISSAS = (Decimal("1"), Decimal("2"), Decimal("2.5"), Decimal("5"))
_NICE_STEPS = tuple(sorted({
    mantissa * (Decimal(10) ** exponent)
    for exponent in range(-7, 4) for mantissa in _NICE_MANTISSAS
}))


def parse_metric(value) -> str:
    key = str(value or "").strip().lower()
    return key if key in METRIC_COLUMNS else DEFAULT_METRIC


def parse_step(value) -> Decimal | None:
    """Return a positive Decimal step, or ``None`` for auto/default/invalid values."""
    text = str(value or "").strip().lower()
    if not text or text == "auto":
        return None
    try:
        step = Decimal(text)
    except InvalidOperation:
        return None
    return step if step.is_finite() and step > 0 else None


def _floor_to(value: Decimal, step: Decimal) -> Decimal:
    return (value / step).to_integral_value(rounding="ROUND_FLOOR") * step


def _ceil_to(value: Decimal, step: Decimal) -> Decimal:
    return (value / step).to_integral_value(rounding="ROUND_CEILING") * step


def _places(step: Decimal) -> int:
    return max(4, -step.normalize().as_tuple().exponent)


def _fmt(value: Decimal, places: int) -> str:
    return f"{value:.{places}f}"


def choose_step(low: Decimal, high: Decimal, ordered: list[Decimal],
                *, max_buckets: int = MAX_BUCKETS) -> Decimal:
    """Pick a nice step sized for the dense part (up to p95) with ~10-12 detailed bands."""
    if high <= low:
        return Decimal("1")
    dense_end = ordered[min(len(ordered) - 1, int(0.95 * (len(ordered) - 1)))]
    if dense_end <= low:
        dense_end = high
    target = (dense_end - low) / Decimal(max(1, max_buckets - 2))
    for step in _NICE_STEPS:
        if step >= target:
            return step
    return _NICE_STEPS[-1]


def histogram(values: list[Decimal], *, step: Decimal | None = None,
              max_buckets: int = MAX_BUCKETS) -> dict:
    """Build a compact histogram dict from parsed non-negative Decimal rates."""
    if not values:
        return {"count": 0, "buckets": [], "step": "0.0000", "all_equal": False}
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
            "all_equal": True, "truncated": False, "overflow_count": 0,
            "buckets": [{
                "low": _fmt(low, places), "high": _fmt(high, places),
                "label": _fmt(low, places), "count": count, "pct": 100.0,
                "last": True, "overflow": False,
            }],
        }
    used_step = step or choose_step(low, high, ordered, max_buckets=max_buckets)
    start = _floor_to(low, used_step)
    cutoff = start + used_step * max_buckets
    overflow = high > cutoff
    places = max(_places(used_step), -min(low, used_step).normalize().as_tuple().exponent
                 if low > 0 else 0)
    if not overflow:
        number = max(1, int((_ceil_to(high, used_step) - start) / used_step))
    else:
        number = max_buckets
    buckets: list[dict] = []
    for index in range(number):
        band_low = start + used_step * index
        band_high = band_low + used_step
        last_regular = index == number - 1 and not overflow
        if last_regular:
            bucket_count = sum(1 for value in ordered if band_low <= value <= band_high)
        else:
            bucket_count = sum(1 for value in ordered if band_low <= value < band_high)
        low_text = _fmt(band_low, places)
        high_text = _fmt(band_high, places)
        buckets.append({
            "low": low_text, "high": high_text,
            "label": f"{low_text} – {high_text}",
            "count": bucket_count,
            "pct": round(100.0 * bucket_count / count, 1) if count else 0.0,
            "last": last_regular, "overflow": False,
        })
    overflow_count = 0
    if overflow:
        overflow_count = sum(1 for value in ordered if value >= cutoff)
        cutoff_text = _fmt(cutoff, places)
        buckets.append({
            "low": cutoff_text, "high": None,
            "label": f"≥ {cutoff_text}",
            "count": overflow_count,
            "pct": round(100.0 * overflow_count / count, 1) if count else 0.0,
            "last": True, "overflow": True,
        })
    return {
        "count": count, "min": _fmt(low, places), "max": _fmt(high, places),
        "median": _fmt(median, places), "step": _fmt(used_step, places),
        "all_equal": False, "truncated": overflow, "overflow_count": overflow_count,
        "raw_min": low, "raw_max": high, "buckets": buckets,
    }


def compute_file(path: str | Path, metric: str = DEFAULT_METRIC,
                 step: str | Decimal | None = None) -> dict:
    """Stream one converted CSV and return its histogram plus invalid-row count."""
    metric_key = parse_metric(metric)
    column_name, label = METRIC_COLUMNS[metric_key]
    parsed_step = step if isinstance(step, Decimal) else parse_step(step)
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
    result = histogram(values, step=parsed_step)
    result.update({"metric": metric_key, "metric_label": label, "invalid": invalid,
                   "step_requested": "auto" if parsed_step is None else str(step),
                   "error": None})
    return result
