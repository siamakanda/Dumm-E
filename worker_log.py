"""Structured JSONL worker logs (M10 / D8).

One JSON object per line in ``logs/worker.jsonl`` with ``ts``, ``level``, ``event`` and
``job_id`` wherever a dashboard job is involved. Read back on the System page.
"""
from __future__ import annotations

import json
from pathlib import Path

import config
import db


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
    try:
        config.append_jsonl(Path(config.WORKER_LOG), record)
    except OSError:
        pass
    return record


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
