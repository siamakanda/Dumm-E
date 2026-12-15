"""SQLite online backups and a verified restore command (M10 / D8).

Uses SQLite's online backup API so a backup is a consistent snapshot even while WAL is active.
Restores validate the backup first, keep a pre-restore safety copy, clear stale WAL/SHM files and
replace the live database atomically. Stop the web and worker services before restoring.
"""
from __future__ import annotations

import datetime as dt
import os
import sqlite3
from pathlib import Path

import config

_REQUIRED_TABLES = ("jobs", "job_events", "job_files", "settings")
_BACKUP_GLOB = "dumm_e-*.db"


def backup_database(now: dt.datetime | None = None, *, target_dir: str | Path | None = None,
                    keep: int | None = None, source: str | Path | None = None) -> Path:
    """Write a consistent snapshot into ``data/backups`` and rotate old snapshots."""
    source_path = Path(source or config.ASSIGNMENTS_DB)
    if not source_path.is_file():
        raise FileNotFoundError(f"database not found: {source_path}")
    directory = Path(target_dir or config.BACKUP_DIR)
    directory.mkdir(parents=True, exist_ok=True)
    moment = now or dt.datetime.now(dt.timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=dt.timezone.utc)
    destination = _unique_path(directory, f"dumm_e-{moment.strftime('%Y%m%d-%H%M%S')}.db")
    _copy_online(source_path, destination)
    validate_backup(destination)
    _rotate(directory, config.BACKUP_KEEP if keep is None else int(keep))
    return destination


def validate_backup(backup_path: str | Path) -> dict:
    """Require SQLite integrity plus the tables that make it a Dumm-E database."""
    path = Path(backup_path)
    if not path.is_file():
        raise FileNotFoundError(f"backup not found: {path}")
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        raise ValueError(f"cannot open backup {path}: {exc}") from exc
    try:
        try:
            rows = conn.execute("PRAGMA integrity_check").fetchall()
        except sqlite3.DatabaseError as exc:
            raise ValueError(f"backup {path} is not a valid SQLite database: {exc}") from exc
        integrity = [str(row[0]) for row in rows]
        if integrity != ["ok"]:
            raise ValueError("backup failed SQLite integrity_check: "
                             + "; ".join(integrity)[:200])
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        missing = [table for table in _REQUIRED_TABLES if table not in tables]
        if missing:
            raise ValueError("backup is not a Dumm-E database (missing tables: "
                             + ", ".join(missing) + ")")
        jobs_count = int(conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0])
        assignments_count = (int(conn.execute(
            "SELECT COUNT(*) FROM assignments").fetchone()[0])
            if "assignments" in tables else 0)
    finally:
        conn.close()
    return {"path": str(path), "integrity": "ok", "tables": sorted(tables),
            "jobs": jobs_count, "assignments": assignments_count}


def restore_database(backup_path: str | Path, *, target: str | Path | None = None,
                     verify_only: bool = False, target_dir: str | Path | None = None,
                     now: dt.datetime | None = None) -> dict:
    """Validate a backup and restore it into the live database.

    With ``verify_only=True`` only the validation runs. Otherwise the current database (if any)
    is first snapshotted into a pre-restore safety copy and stale WAL/SHM sidecars are removed
    before the validated backup is moved into place.
    """
    info = validate_backup(backup_path)
    if verify_only:
        return {**info, "verified": True}
    source_backup = Path(backup_path)
    target_path = Path(target or config.ASSIGNMENTS_DB)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    moment = now or dt.datetime.now(dt.timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=dt.timezone.utc)
    safety_copy = None
    if target_path.is_file():
        safety_dir = Path(target_dir or config.BACKUP_DIR)
        safety_dir.mkdir(parents=True, exist_ok=True)
        safety_copy = _unique_path(
            safety_dir, f"pre-restore-{moment.strftime('%Y%m%d-%H%M%S')}.db")
        _copy_online(target_path, safety_copy)
        validate_backup(safety_copy)
        _rotate(safety_dir, config.BACKUP_KEEP)
    temporary = target_path.with_name(target_path.name + ".restore-tmp")
    try:
        _copy_online(source_backup, temporary)
        validate_backup(temporary)
        for suffix in ("-wal", "-shm"):
            Path(str(target_path) + suffix).unlink(missing_ok=True)
        os.replace(temporary, target_path)
    finally:
        temporary.unlink(missing_ok=True)
    restored = validate_backup(target_path)
    return {"restored": str(target_path), "backup": str(source_backup),
            "safety_copy": str(safety_copy) if safety_copy else None,
            **restored}


def _copy_online(source: Path, destination: Path) -> None:
    src = sqlite3.connect(str(source), timeout=30)
    dst = sqlite3.connect(str(destination))
    try:
        src.backup(dst)
        # Keep snapshots single-file: switch the copy out of WAL and roll any sidecar in.
        dst.execute("PRAGMA journal_mode=DELETE")
        dst.commit()
    finally:
        dst.close()
        src.close()
    for suffix in ("-wal", "-shm"):
        Path(str(destination) + suffix).unlink(missing_ok=True)


def _unique_path(directory: Path, name: str) -> Path:
    candidate = directory / name
    if not candidate.exists():
        return candidate
    stem, suffix = candidate.stem, candidate.suffix
    for index in range(1, 1000):
        alternate = directory / f"{stem}-{index}{suffix}"
        if not alternate.exists():
            return alternate
    raise OSError(f"could not find a free backup name in {directory}")


def _rotate(directory: Path, keep: int) -> int:
    keep = max(1, int(keep))
    backups = sorted(directory.glob(_BACKUP_GLOB),
                     key=lambda path: (path.stat().st_mtime_ns, path.name))
    removed = 0
    for stale in backups[:-keep]:
        try:
            stale.unlink()
            removed += 1
        except OSError:
            pass
    return removed
