"""Structured JSONL worker logs (M10 / D8).

One JSON object per line in ``logs/worker.jsonl`` with ``ts``, ``level``, ``event`` and
``job_id`` wherever a dashboard job is involved. Read back on the System page.
"""
from __future__ import annotations

from pathlib import Path

import config
import db
import jsonl_log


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
    jsonl_log.append(
        Path(config.WORKER_LOG), record,
        max_bytes=getattr(config, "WORKER_LOG_MAX_BYTES", 0))
    return record


def tail(limit: int = 20, *, path: str | Path | None = None) -> list[dict]:
    """The newest ``limit`` parsed records, newest first (malformed lines are skipped)."""
    parsed = jsonl_log.records(
        Path(path or config.WORKER_LOG), rotations=1, include_rotated=False)
    return list(reversed(parsed))[:max(1, int(limit))]
