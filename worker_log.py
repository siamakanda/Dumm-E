"""Structured JSONL worker logs (M10 / D8).

One JSON object per line in ``logs/worker.jsonl`` with ``ts``, ``level``, ``event`` and
``job_id`` wherever a dashboard job is involved. Read back on the System page.
"""
from __future__ import annotations

import json
import threading
from pathlib import Path

import config
import db

_WRITE_LOCK = threading.Lock()


def emit(event: str, *, level: str = "info", job_id: int | None = None,
         message: str | None = None, **fields) -> dict:
    """Append one structured event; logging failures never interrupt the worker."""
    record: dict = {"ts": db.now_utc(), "level": str(level).lower(), "event": str(event)}
    if job_id is not None:
        try:
            record["job_id"] = int(job_id)
        except (TypeError, ValueError):
            record["job_id"] = job_id
    if message:
        record["message"] = str(message)
    for key, value in fields.items():
        if value is not None:
            record[key] = value
    path = Path(config.WORKER_LOG)
    try:
        with _WRITE_LOCK:
            _rotate_if_needed(path)
            config.append_jsonl(path, record)
    except OSError:
        pass
    return record


def _rotate_if_needed(path: Path) -> None:
    limit = int(config.WORKER_LOG_MAX_BYTES)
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


def tail(limit: int = 20, *, path: str | Path | None = None) -> list[dict]:
    """The newest ``limit`` parsed records, newest first (malformed lines are skipped)."""
    target = Path(path or config.WORKER_LOG)
    if not target.is_file():
        return []
    try:
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    limit = max(1, int(limit))
    records: list[dict] = []
    for line in reversed(lines):
        if len(records) >= limit:
            break
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            records.append(item)
    return records
