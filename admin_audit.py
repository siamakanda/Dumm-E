"""Append-only administrative audit log (`data/admin_audit.jsonl`).

Records operator mutations that are not preserved by job rows - notably task deletion (which
removes `job_events`) and learned-mapping changes. Best effort and never raises.
"""
from __future__ import annotations

from pathlib import Path

import config
import db
import jsonl_log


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
    jsonl_log.append(
        Path(config.ADMIN_AUDIT), record,
        max_bytes=getattr(config, "ADMIN_AUDIT_MAX_BYTES", 0),
        rotations=getattr(config, "ADMIN_AUDIT_ROTATIONS", 3))
    return record


def records(*, path: str | Path | None = None, include_rotated: bool = True) -> list[dict]:
    return jsonl_log.records(
        Path(path or config.ADMIN_AUDIT),
        rotations=getattr(config, "ADMIN_AUDIT_ROTATIONS", 3),
        include_rotated=include_rotated)
