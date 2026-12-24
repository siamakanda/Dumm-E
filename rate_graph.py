"""Rate-distribution histograms for a converted rate deck and active-deck comparison.

Pure aggregation over Decimal rate strings: no pandas import and no whole-file DataFrame in
memory. The web layer streams one converted CSV at a time with ``csv.reader``.

Auto band selection focuses detail on the dense part of the rate distribution (up to the 95th
percentile) and groups the long tail into one explicit overflow bar, so a few expensive rates do
not flatten the whole graph into one bucket.
"""
from __future__ import annotations

import csv
import math
from bisect import bisect_left, bisect_right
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


def _parse_value(text) -> Decimal | None:
    raw = "" if text is None else str(text).strip()
    if not raw:
        return None
    try:
        value = Decimal(raw)
    except (InvalidOperation, ValueError):
        return None
    return value if value.is_finite() and value >= 0 else None


def _floor_to(value: Decimal, step: Decimal) -> Decimal:
    return (value / step).to_integral_value(rounding="ROUND_FLOOR") * step


def _ceil_to(value: Decimal, step: Decimal) -> Decimal:
    return (value / step).to_integral_value(rounding="ROUND_CEILING") * step


def _places(step: Decimal, low: Decimal) -> int:
    low_places = -low.normalize().as_tuple().exponent if low > 0 else 0
    return max(4, -step.normalize().as_tuple().exponent, low_places)


def _fmt(value: Decimal, places: int) -> str:
    return f"{value:.{places}f}"


def _median(ordered: list[Decimal]) -> Decimal:
    middle = len(ordered) // 2
    return (ordered[middle] if len(ordered) % 2
            else (ordered[middle - 1] + ordered[middle]) / Decimal(2))


def _series_summary(values: list[Decimal], places: int) -> dict:
    ordered = sorted(values)
    if not ordered:
        return {"count": 0, "min": "—", "max": "—", "median": "—"}
    return {
        "count": len(ordered),
        "min": _fmt(ordered[0], places),
        "max": _fmt(ordered[-1], places),
        "median": _fmt(_median(ordered), places),
    }


def _with_cumulative(result: dict) -> dict:
    """Add running prefix totals from the lowest band through each band."""
    old_total = int((result.get("old") or {}).get("count") or 0)
    new_total = int((result.get("new") or {}).get("count") or 0)
    old_cum = 0
    new_cum = 0
    for bucket in result.get("buckets") or []:
        old_cum += int(bucket.get("old_count") or 0)
        new_cum += int(bucket.get("new_count") or 0)
        bucket["old_cumulative"] = old_cum
        bucket["new_cumulative"] = new_cum
        bucket["old_cumulative_pct"] = (
            round(100.0 * old_cum / old_total, 1) if old_total else 0.0)
        bucket["new_cumulative_pct"] = (
            round(100.0 * new_cum / new_total, 1) if new_total else 0.0)
        bucket["cumulative_diff"] = new_cum - old_cum
        if bucket.get("overflow"):
            bucket["cumulative_label"] = f"All Rates ({bucket.get('label', '')})"
        elif bucket.get("last"):
            bucket["cumulative_label"] = f"Up To {bucket.get('high', '')} (Inclusive)"
        else:
            bucket["cumulative_label"] = f"Below {bucket.get('high', '')}"
    return result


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


def _build_buckets(old_values: list[Decimal], new_values: list[Decimal],
                   *, step: Decimal | None = None,
                   max_buckets: int = MAX_BUCKETS) -> dict:
    combined = sorted(old_values + new_values)
    if not combined:
        return _with_cumulative({
            "old": {"count": 0, "min": "—", "max": "—", "median": "—"},
            "new": {"count": 0, "min": "—", "max": "—", "median": "—"},
            "step": "0.0000", "all_equal": False, "truncated": False,
            "overflow_count": 0, "overflow_old": 0, "overflow_new": 0,
            "buckets": [],
        })
    low, high = combined[0], combined[-1]
    if low == high:
        places = _places(Decimal(1), low)
        old_sorted, new_sorted = sorted(old_values), sorted(new_values)
        old_summary = _series_summary(old_sorted, places)
        new_summary = _series_summary(new_sorted, places)
        return _with_cumulative({
            "old": old_summary, "new": new_summary,
            "step": _fmt(Decimal(0), places), "all_equal": True, "truncated": False,
            "overflow_count": 0, "overflow_old": 0, "overflow_new": 0,
            "buckets": [{
                "low": _fmt(low, places), "high": _fmt(high, places),
                "label": _fmt(low, places),
                "old_count": len(old_values), "new_count": len(new_values),
                "old_pct": 100.0 if old_values else 0.0,
                "new_pct": 100.0 if new_values else 0.0,
                "diff": len(new_values) - len(old_values),
                "last": True, "overflow": False,
            }],
        })
    used_step = step or choose_step(low, high, combined, max_buckets=max_buckets)
    start = _floor_to(low, used_step)
    cutoff = start + used_step * max_buckets
    overflow = high > cutoff
    places = _places(used_step, low)
    if overflow:
        number = max_buckets
    else:
        number = max(1, int((_ceil_to(high, used_step) - start) / used_step))
    old_sorted, new_sorted = sorted(old_values), sorted(new_values)
    buckets: list[dict] = []
    for index in range(number):
        band_low = start + used_step * index
        band_high = band_low + used_step
        last_regular = index == number - 1 and not overflow
        if last_regular:
            old_count = (bisect_right(old_sorted, band_high)
                         - bisect_left(old_sorted, band_low))
            new_count = (bisect_right(new_sorted, band_high)
                         - bisect_left(new_sorted, band_low))
        else:
            old_count = (bisect_left(old_sorted, band_high)
                         - bisect_left(old_sorted, band_low))
            new_count = (bisect_left(new_sorted, band_high)
                         - bisect_left(new_sorted, band_low))
        low_text = _fmt(band_low, places)
        high_text = _fmt(band_high, places)
        buckets.append({
            "low": low_text, "high": high_text,
            "label": f"{low_text} – {high_text}",
            "old_count": old_count, "new_count": new_count,
            "old_pct": round(100.0 * old_count / len(old_values), 1) if old_values else 0.0,
            "new_pct": round(100.0 * new_count / len(new_values), 1) if new_values else 0.0,
            "diff": new_count - old_count,
            "last": last_regular, "overflow": False,
        })
    overflow_old = overflow_new = 0
    if overflow:
        overflow_old = len(old_sorted) - bisect_left(old_sorted, cutoff)
        overflow_new = len(new_sorted) - bisect_left(new_sorted, cutoff)
        cutoff_text = _fmt(cutoff, places)
        buckets.append({
            "low": cutoff_text, "high": None,
            "label": f"≥ {cutoff_text}",
            "old_count": overflow_old, "new_count": overflow_new,
            "old_pct": round(100.0 * overflow_old / len(old_values), 1) if old_values else 0.0,
            "new_pct": round(100.0 * overflow_new / len(new_values), 1) if new_values else 0.0,
            "diff": overflow_new - overflow_old,
            "last": True, "overflow": True,
        })
    return _with_cumulative({
        "old": _series_summary(old_sorted, places),
        "new": _series_summary(new_sorted, places),
        "step": _fmt(used_step, places), "all_equal": False, "truncated": overflow,
        "overflow_count": overflow_old + overflow_new,
        "overflow_old": overflow_old, "overflow_new": overflow_new,
        "buckets": buckets,
    })


def compare_histograms(old_values: list[Decimal], new_values: list[Decimal], *,
                       step: Decimal | None = None,
                       max_buckets: int = MAX_BUCKETS) -> dict:
    """Shared price bands with old/active and new/uploaded counts in each band."""
    result = _build_buckets(list(old_values), list(new_values), step=step,
                            max_buckets=max_buckets)
    result["old"]["invalid"] = 0
    result["new"]["invalid"] = 0
    return result


def compare_values(old_raw, new_raw, *, step: Decimal | None = None) -> dict:
    """Build a comparison from raw old/new rate strings (invalid values are counted)."""
    old_values, old_invalid = [], 0
    for text in old_raw or ():
        value = _parse_value(text)
        if value is None:
            old_invalid += 1
        else:
            old_values.append(value)
    new_values, new_invalid = [], 0
    for text in new_raw or ():
        value = _parse_value(text)
        if value is None:
            new_invalid += 1
        else:
            new_values.append(value)
    result = _build_buckets(old_values, new_values, step=step)
    result["old"]["invalid"] = old_invalid
    result["new"]["invalid"] = new_invalid
    return result


def histogram(values: list[Decimal], *, step: Decimal | None = None,
              max_buckets: int = MAX_BUCKETS) -> dict:
    """Single-deck histogram shape used when no active-deck comparison is available."""
    compared = compare_histograms([], values, step=step, max_buckets=max_buckets)
    new = compared["new"]
    return {
        "count": new["count"], "min": new["min"], "max": new["max"],
        "median": new["median"], "step": compared["step"],
        "all_equal": compared["all_equal"], "truncated": compared["truncated"],
        "overflow_count": compared["overflow_new"], "buckets": [{
            "low": bucket["low"], "high": bucket["high"], "label": bucket["label"],
            "count": bucket["new_count"], "pct": bucket["new_pct"],
            "cumulative_count": bucket["new_cumulative"],
            "cumulative_pct": bucket["new_cumulative_pct"],
            "cumulative_label": bucket["cumulative_label"],
            "last": bucket["last"], "overflow": bucket["overflow"],
        } for bucket in compared["buckets"]],
    }


def compute_file(path: str | Path, metric: str = DEFAULT_METRIC,
                 step: str | Decimal | None = None) -> dict:
    """Stream one converted CSV and return its single-deck histogram plus invalid-row count."""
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
                        "invalid": 0, "buckets": [], "error": "uploaded deck is empty"}
            try:
                index = header.index(column_name)
            except ValueError:
                return {"metric": metric_key, "metric_label": label, "count": 0,
                        "invalid": 0, "buckets": [],
                        "error": f"column '{column_name}' is missing from the uploaded deck"}
            for row in reader:
                if len(row) <= index:
                    invalid += 1
                    continue
                text = str(row[index]).strip()
                value = _parse_value(text)
                if value is None:
                    invalid += 1
                    continue
                values.append(value)
    except OSError as exc:
        return {"metric": metric_key, "metric_label": label, "count": 0, "invalid": 0,
                "buckets": [], "error": f"could not read uploaded deck: {exc}"}
    result = histogram(values, step=parsed_step)
    result.update({"metric": metric_key, "metric_label": label, "invalid": invalid,
                   "error": None})
    return result


def _axis_maximum(value: int) -> int:
    if value <= 0:
        return 1
    magnitude = 10 ** int(math.floor(math.log10(value)))
    for multiplier in (1, 1.2, 1.5, 2, 2.4, 2.5, 3, 4, 5, 6, 8, 10):
        candidate = int(round(multiplier * magnitude))
        if candidate >= value:
            return candidate
    return 10 * magnitude


def combo_chart(buckets, *, total_new: int = 0, total_old: int = 0,
                single: bool = False, width: int = 900, height: int = 340) -> dict:
    """Server-side geometry for grouped band bars plus cumulative step lines."""
    left, right, top, bottom = 64, 18, 22, 68
    plot_width = width - left - right
    plot_height = height - top - bottom
    baseline = height - bottom
    items = list(buckets or [])
    axis_max = _axis_maximum(max(int(total_new or 0), int(total_old or 0), 1))
    ticks = []
    for fraction in (0.0, 0.25, 0.5, 0.75, 1.0):
        y = round(baseline - plot_height * fraction, 2)
        ticks.append({"y": y, "label": f"{int(round(axis_max * fraction)):,}"})
    slot = plot_width / max(1, len(items))
    if single:
        bar_width = max(8.0, min(30.0, slot * 0.52))
    else:
        bar_width = max(4.0, min(22.0, slot * 0.29))
    gap = 2.0
    bars = []
    new_points = []
    old_points = []
    new_path = [f"M {left:.2f} {baseline:.2f}"]
    old_path = [f"M {left:.2f} {baseline:.2f}"]

    for index, bucket in enumerate(items):
        center = left + slot * (index + 0.5)
        band_end = round(left + slot * (index + 1), 2)
        if single:
            new_count = int(bucket.get("new_count", bucket.get("count", 0)) or 0)
            old_count = 0
            new_cum = int(bucket.get("new_cumulative",
                                     bucket.get("cumulative_count", 0)) or 0)
            old_cum = 0
            new_pct = float(bucket.get("new_pct", bucket.get("pct", 0.0)) or 0.0)
            old_pct = 0.0
            new_cum_pct = float(bucket.get("new_cumulative_pct",
                                           bucket.get("cumulative_pct", 0.0)) or 0.0)
            old_cum_pct = 0.0
            new_x = round(center - bar_width / 2, 2)
            old_x = round(center, 2)
        else:
            new_count = int(bucket.get("new_count", 0) or 0)
            old_count = int(bucket.get("old_count", 0) or 0)
            new_cum = int(bucket.get("new_cumulative", 0) or 0)
            old_cum = int(bucket.get("old_cumulative", 0) or 0)
            new_pct = float(bucket.get("new_pct", 0.0) or 0.0)
            old_pct = float(bucket.get("old_pct", 0.0) or 0.0)
            new_cum_pct = float(bucket.get("new_cumulative_pct", 0.0) or 0.0)
            old_cum_pct = float(bucket.get("old_cumulative_pct", 0.0) or 0.0)
            new_x = round(center - gap / 2 - bar_width, 2)
            old_x = round(center + gap / 2, 2)
        new_height = (round(plot_height * new_count / axis_max)
                      if new_count else 0)
        old_height = (round(plot_height * old_count / axis_max)
                      if old_count else 0)
        if new_count and new_height == 0:
            new_height = 1
        if old_count and old_height == 0:
            old_height = 1
        new_y = round(baseline - new_height, 2)
        old_y = round(baseline - old_height, 2)
        new_cum_y = round(baseline - plot_height * new_cum / axis_max, 2)
        old_cum_y = round(baseline - plot_height * old_cum / axis_max, 2)
        if new_cum and new_cum_y >= baseline:
            new_cum_y = baseline - 1
        if old_cum and old_cum_y >= baseline:
            old_cum_y = baseline - 1
        tick = f"≥{bucket.get('low', '')}" if bucket.get("overflow") else bucket.get("low", "")
        band_label = (bucket.get("label") if bucket.get("overflow")
                      else f"{bucket.get('low', '')} – {bucket.get('high', '')}"
                      + (" (inclusive)" if bucket.get("last") else ""))
        entry = {
            **bucket,
            "center": round(center, 2),
            "new_x": new_x, "old_x": old_x,
            "new_width": round(bar_width, 2), "old_width": round(bar_width, 2),
            "new_y": new_y, "old_y": old_y,
            "new_height": new_height, "old_height": old_height,
            "new_count": new_count, "old_count": old_count,
            "new_pct": new_pct, "old_pct": old_pct,
            "new_cumulative": new_cum, "old_cumulative": old_cum,
            "new_cumulative_pct": new_cum_pct, "old_cumulative_pct": old_cum_pct,
            "tick": tick, "band_label": band_label,
        }
        bars.append(entry)
        new_path.append(f"H {band_end:.2f} V {new_cum_y:.2f}")
        new_points.append({**entry, "cx": band_end, "cy": new_cum_y})
        if not single:
            old_path.append(f"H {band_end:.2f} V {old_cum_y:.2f}")
            old_points.append({**entry, "cx": band_end, "cy": old_cum_y})

    return {
        "width": width, "height": height, "left": left, "right": right,
        "top": top, "bottom": bottom, "plot_width": plot_width,
        "plot_height": plot_height, "baseline": baseline, "axis_max": axis_max,
        "ticks": ticks, "bars": bars, "new_points": new_points,
        "old_points": old_points,
        "new_path": " ".join(new_path), "old_path": " ".join(old_path),
        "single": single, "band_count": len(items),
    }
