"""Append-only administrative audit log (`data/admin_audit.jsonl`).

Records operator mutations that are not preserved by job rows - notably task deletion (which
removes `job_events`) and learned-mapping changes. Best effort and never raises.
"""
from __future__ import annotations

import json
import threading
from pathlib import Path

import config
import db

_WRITE_LOCK = threading.Lock()


def emit(event: str, *, actor: str = "system", target_type: str | None = None,
         target_id=None, details: dict | None = None, **fields) -> dict:
    record: dict = {"ts": db.now_utc(), "event": str(event), "actor": str(actor or "unknown")}
    if target_type is not None:
        record["target_type"] = str(target_type)
    if target_id is not None:
        try:
            record["target_id"] = int(target_id)
        except (TypeError, ValueError):
            record["target_id"] = str(target_id)
    if details:
        record["details"] = details
    for key, value in fields.items():
        if value is not None:
            record[key] = value
    path = Path(config.ADMIN_AUDIT)
    try:
        with _WRITE_LOCK:
            _rotate_if_needed(path)
            config.append_jsonl(path, record)
    except OSError:
        pass
    return record


def _rotation_count() -> int:
    try:
        return max(1, int(getattr(config, "ADMIN_AUDIT_ROTATIONS", 3) or 1))
    except (TypeError, ValueError):
        return 1


def _segment_paths(target: Path) -> list[Path]:
    count = _rotation_count()
    return [Path(f"{target}.{index}") for index in range(count, 0, -1)] + [target]


def _rotate_if_needed(path: Path) -> None:
    limit = int(getattr(config, "ADMIN_AUDIT_MAX_BYTES", 0))
    if limit <= 0:
        return
    try:
        size = path.stat().st_size
    except OSError:
        return
    if size < limit:
        return
    count = _rotation_count()
    try:
        if count <= 1:
            backup = path.with_name(path.name + ".1")
            backup.unlink(missing_ok=True)
            path.rename(backup)
            return
        path.with_name(f"{path.name}.{count}").unlink(missing_ok=True)
        for index in range(count - 1, 0, -1):
            source = path.with_name(f"{path.name}.{index}")
            if source.exists():
                source.replace(path.with_name(f"{path.name}.{index + 1}"))
        path.replace(path.with_name(path.name + ".1"))
    except OSError:
        pass


def records(*, path: str | Path | None = None, include_rotated: bool = True) -> list[dict]:
    target = Path(path or config.ADMIN_AUDIT)
    sources = _segment_paths(target) if include_rotated else [target]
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
