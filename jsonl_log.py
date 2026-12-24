"""Shared append-only JSONL files: per-path locking, size rotation and tolerant reading.

Every structured log (admin audit, web/security, worker, timing) is one JSON object per line.
This helper owns the parts that used to be copied four times: serialising writers on the same
file, rotating at a size limit and parsing records while skipping malformed lines. Callers keep
their own record schema and redaction rules.
"""
from __future__ import annotations

import json
import threading
from pathlib import Path

import config

_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()



def _lock_for(path: Path) -> threading.Lock:
    try:
        key = str(path.resolve())
    except OSError:
        key = str(path)
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = _LOCKS[key] = threading.Lock()
        return lock



def int_setting(value, default: int = 0) -> int:
    """Parse a size/rotation setting leniently; malformed values fall back to ``default``."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default



def rotation_count(value, default: int = 1) -> int:
    return max(1, int_setting(value, default))



def _segment_paths(target: Path, rotations: int) -> list[Path]:
    return [Path(f"{target}.{index}") for index in range(rotations, 0, -1)] + [target]



def _rotate_if_needed(path: Path, max_bytes: int, rotations: int) -> None:
    if max_bytes <= 0:
        return
    try:
        size = path.stat().st_size
    except OSError:
        return
    if size < max_bytes:
        return
    try:
        if rotations <= 1:
            backup = path.with_name(path.name + ".1")
            backup.unlink(missing_ok=True)
            path.rename(backup)
            return
        path.with_name(f"{path.name}.{rotations}").unlink(missing_ok=True)
        for index in range(rotations - 1, 0, -1):
            source = path.with_name(f"{path.name}.{index}")
            if source.exists():
                source.replace(path.with_name(f"{path.name}.{index + 1}"))
        path.replace(path.with_name(path.name + ".1"))
    except OSError:
        pass



def append(path: str | Path, record: dict, *, max_bytes=0, rotations=1) -> bool:
    """Append one record, rotating first when the file is at its limit. Never raises."""
    target = Path(path)
    limit = int_setting(max_bytes, 0)
    count = rotation_count(rotations)
    try:
        with _lock_for(target):
            _rotate_if_needed(target, limit, count)
            config.append_jsonl(target, record)
        return True
    except OSError:
        return False



def records(path: str | Path, *, rotations=1, include_rotated: bool = True) -> list[dict]:
    """Parsed records in chronological order (oldest rotated segment first, then current)."""
    target = Path(path)
    count = rotation_count(rotations)
    sources = _segment_paths(target, count) if include_rotated else [target]
    out: list[dict] = []
    for source in sources:
        if not source.is_file():
            continue
        try:
            lines = source.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict):
                out.append(item)
    return out



def tail(path: str | Path, limit: int = 20, *, rotations=1) -> list[dict]:
    """Newest ``limit`` parsed records, newest first."""
    ordered = records(path, rotations=rotations, include_rotated=True)
    return list(reversed(ordered))[:max(1, int(limit))]
