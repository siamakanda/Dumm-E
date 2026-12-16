"""Lightweight timing telemetry (JSONL): measures small executions for profiling.

Records go to ``logs/timings.jsonl`` (size-rotated to ``.1``) and are summarized on the System
page and by ``dumm_e.py --timing-report``. Recording never raises and can be disabled with
``TIMING_ENABLED=0``.
"""
from __future__ import annotations

import contextlib
import json
import math
import threading
import time
from pathlib import Path

import config
import db

_LOCK = threading.Lock()


def enabled() -> bool:
    return bool(getattr(config, "TIMING_ENABLED", False))


def record(name: str, ms: float, *, scope: str = "app", **fields) -> dict | None:
    if not enabled():
        return None
    entry: dict = {"ts": db.now_utc(), "scope": str(scope), "name": str(name),
                   "ms": round(max(0.0, float(ms)), 2)}
    for key, value in fields.items():
        if value is not None:
            entry[key] = value
    path = Path(config.TIMING_LOG)
    try:
        with _LOCK:
            _rotate_if_needed(path)
            config.append_jsonl(path, entry)
    except OSError:
        pass
    return entry


@contextlib.contextmanager
def timed(name: str, *, scope: str = "app", **fields):
    if not enabled():
        yield
        return
    started = time.perf_counter()
    try:
        yield
    finally:
        record(name, (time.perf_counter() - started) * 1000.0, scope=scope, **fields)


def _rotate_if_needed(path: Path) -> None:
    limit = int(getattr(config, "TIMING_LOG_MAX_BYTES", 0))
    if limit <= 0:
        return
    try:
        size = path.stat().st_size
    except OSError:
        return
    if size < limit:
        return
    backup = path.with_name(path.name + ".1")
    try:
        backup.unlink(missing_ok=True)
        path.rename(backup)
    except OSError:
        pass


def read_records(*, limit: int = 5000, path: str | Path | None = None) -> list[dict]:
    target = Path(path or config.TIMING_LOG)
    if not target.is_file():
        return []
    try:
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    records: list[dict] = []
    for line in lines[-max(1, int(limit)):]:
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict) and "name" in item and "ms" in item:
            records.append(item)
    return records


def summarize(*, limit: int = 5000, path: str | Path | None = None) -> list[dict]:
    """Aggregate timing records by (scope, name), biggest total first."""
    groups: dict[tuple[str, str], list[float]] = {}
    for record in read_records(limit=limit, path=path):
        key = (str(record.get("scope") or "app"), str(record.get("name")))
        try:
            value = float(record.get("ms"))
        except (TypeError, ValueError):
            continue
        groups.setdefault(key, []).append(value)
    out: list[dict] = []
    for (scope, name), values in groups.items():
        ordered = sorted(values)
        p95_index = max(0, math.ceil(0.95 * len(ordered)) - 1)
        total = sum(ordered)
        out.append({
            "scope": scope,
            "name": name,
            "count": len(ordered),
            "total_ms": round(total, 2),
            "avg_ms": round(total / len(ordered), 2),
            "max_ms": round(ordered[-1], 2),
            "p95_ms": round(ordered[p95_index], 2),
        })
    out.sort(key=lambda item: (-item["total_ms"], item["scope"], item["name"]))
    return out
