"""Conservative archive cleanup: only unreferenced files older than retention are removed.

Files referenced by any ``job_files`` row (inbox archives, converted CSVs) are never touched.
"""
from __future__ import annotations

import datetime as dt
import sqlite3
from pathlib import Path

import config
import db


def plan_archive_cleanup(*, days: int | None = None, now: dt.datetime | None = None,
                         archive_dir: str | Path | None = None,
                         conn: sqlite3.Connection | None = None) -> dict:
    """Return the archived files that would be deleted, without changing anything."""
    days = int(config.ARCHIVE_RETENTION_DAYS if days is None else days)
    moment = now or dt.datetime.now(dt.timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=dt.timezone.utc)
    cutoff_ts = moment.timestamp() - days * 86400
    root = Path(archive_dir or config.ARCHIVE_DIR)
    owned = conn is None
    active = conn or db.connect()
    try:
        referenced: set[str] = set()
        for row in active.execute("SELECT path FROM job_files WHERE path IS NOT NULL"):
            raw = str(row[0])
            referenced.add(raw)
            try:
                referenced.add(str(Path(raw).resolve()))
            except OSError:
                pass
    finally:
        if owned:
            active.close()
    files: list[dict] = []
    if root.is_dir():
        for path in root.rglob("*"):
            if not path.is_file():
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            if stat.st_mtime >= cutoff_ts:
                continue
            try:
                candidates = {str(path), str(path.resolve())}
            except OSError:
                candidates = {str(path)}
            if candidates & referenced:
                continue
            files.append({
                "path": str(path),
                "size_bytes": stat.st_size,
                "modified_at": dt.datetime.fromtimestamp(
                    stat.st_mtime, tz=dt.timezone.utc).strftime(config.UTC_FORMAT),
            })
    files.sort(key=lambda item: item["path"])
    cutoff_iso = dt.datetime.fromtimestamp(
        cutoff_ts, tz=dt.timezone.utc).strftime(config.UTC_FORMAT)
    return {
        "days": days,
        "root": str(root),
        "cutoff": cutoff_iso,
        "files": files,
        "would_delete": len(files),
        "total_bytes": sum(item["size_bytes"] for item in files),
    }


def cleanup_archive(*, days: int | None = None, dry_run: bool = True,
                    now: dt.datetime | None = None,
                    archive_dir: str | Path | None = None,
                    conn: sqlite3.Connection | None = None) -> dict:
    """Delete old unreferenced archived files unless dry_run; removes emptied subdirectories."""
    plan = plan_archive_cleanup(days=days, now=now, archive_dir=archive_dir, conn=conn)
    deleted: list[str] = []
    errors: list[dict] = []
    if not dry_run:
        for item in plan["files"]:
            try:
                Path(item["path"]).unlink()
                deleted.append(item["path"])
            except OSError as exc:
                errors.append({"path": item["path"], "error": str(exc)})
        _remove_empty_dirs(Path(plan["root"]))
    return {
        **plan,
        "dry_run": bool(dry_run),
        "deleted": deleted,
        "errors": errors,
    }


def _remove_empty_dirs(root: Path) -> int:
    if not root.is_dir():
        return 0
    removed = 0
    try:
        directories = sorted((p for p in root.rglob("*") if p.is_dir()),
                             key=lambda p: len(p.parts), reverse=True)
    except OSError:
        return 0
    for directory in directories:
        try:
            directory.rmdir()
            removed += 1
        except OSError:
            pass
    return removed
