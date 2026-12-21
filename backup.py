"""SQLite online backups and a verified restore command (M10 / D8).

Uses SQLite's online backup API so a backup is a consistent snapshot even while WAL is active.
Restores validate the backup first, keep a pre-restore safety copy, clear stale WAL/SHM files and
replace the live database atomically. Stop the web and worker services before restoring.
"""
from __future__ import annotations

import datetime as dt
import os
import socket
import sqlite3
import tarfile
from pathlib import Path

import config

_REQUIRED_TABLES = ("jobs", "job_events", "job_files", "settings")
_BACKUP_GLOB = "dumm_e-*.db"
_AUDIT_BACKUP_GLOB = "dumm_e-audit-*.tar.gz"
_AUDIT_ARTIFACT_ATTRS = ("ADMIN_AUDIT", "OPERATIONS_LOG", "DECK_RESPONSES",
                          "ASSIGNMENTS_AUDIT")


def backup_database(now: dt.datetime | None = None, *, target_dir: str | Path | None = None,
                    keep: int | None = None, source: str | Path | None = None) -> Path:
    """Write a consistent snapshot into ``data/backups`` and rotate old snapshots."""
    source_path = Path(source or config.ASSIGNMENTS_DB)
    if not source_path.is_file():
        raise FileNotFoundError(f"database not found: {source_path}")
    directory = Path(target_dir or config.BACKUP_DIR)
    directory.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(directory, 0o700)
    except OSError:
        pass
    moment = now or dt.datetime.now(dt.timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=dt.timezone.utc)
    destination = _unique_path(directory, f"dumm_e-{moment.strftime('%Y%m%d-%H%M%S')}.db")
    _copy_online(source_path, destination)
    validate_backup(destination)
    _rotate(directory, config.BACKUP_KEEP if keep is None else int(keep))
    return destination


def backup_audit_files(now: dt.datetime | None = None, *,
                        target_dir: str | Path | None = None, keep: int | None = None,
                        sources: list[str | Path] | None = None) -> Path | None:
    """Archive the local JSONL audit/operations logs next to the DB snapshots (best effort).

    Includes rotated ``.1``/``.2`` segments when present. Returns ``None`` when no artifact exists.
    """
    moment = now or dt.datetime.now(dt.timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=dt.timezone.utc)
    directory = Path(target_dir or config.BACKUP_DIR)
    directory.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(directory, 0o700)
    except OSError:
        pass
    candidates = (
        [Path(source) for source in sources]
        if sources is not None
        else [Path(getattr(config, attr)) for attr in _AUDIT_ARTIFACT_ATTRS]
    )
    files: list[Path] = []
    seen: set[str] = set()
    for candidate in candidates:
        paths = []
        if candidate.is_file():
            paths.append(candidate)
        try:
            paths.extend(sorted(p for p in candidate.parent.glob(candidate.name + ".*")
                                if p.is_file()))
        except OSError:
            pass
        for path in paths:
            if path.name in seen:
                continue
            seen.add(path.name)
            files.append(path)
    if not files:
        return None
    destination = _unique_path(
        directory, f"dumm_e-audit-{moment.strftime('%Y%m%d-%H%M%S')}.tar.gz")
    try:
        with tarfile.open(destination, "w:gz") as archive:
            for path in files:
                archive.add(str(path), arcname=path.name)
    except (OSError, tarfile.TarError) as exc:
        destination.unlink(missing_ok=True)
        raise OSError(f"could not write audit backup: {exc}") from exc
    try:
        os.chmod(destination, 0o600)
    except OSError:
        pass
    _rotate_pattern(directory, _AUDIT_BACKUP_GLOB,
                    config.BACKUP_KEEP if keep is None else int(keep))
    return destination


def latest_backup(*, target_dir: str | Path | None = None) -> Path:
    """The newest snapshot in the backup directory, or raise when none exists."""
    directory = Path(target_dir or config.BACKUP_DIR)
    try:
        backups = sorted(directory.glob(_BACKUP_GLOB),
                         key=lambda path: (path.stat().st_mtime_ns, path.name))
    except OSError as exc:
        raise FileNotFoundError(f"cannot list backups in {directory}: {exc}") from exc
    if not backups:
        raise FileNotFoundError(f"no backups found in {directory}")
    return backups[-1]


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


def live_writers(*, target: str | Path | None = None, now: dt.datetime | None = None,
                 web_host: str | None = None, web_port: int | None = None) -> list[str]:
    """Reasons the live services look active (recent worker heartbeat, local web port open)."""
    reasons: list[str] = []
    target_path = Path(target or config.ASSIGNMENTS_DB)
    moment = now or dt.datetime.now(dt.timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=dt.timezone.utc)
    age = _recent_heartbeat_age(target_path, moment)
    if age is not None:
        reasons.append(f"worker heartbeat is recent ({age}s ago)")
    host = config.WEB_HOST if web_host is None else web_host
    port = config.WEB_PORT if web_port is None else web_port
    if port and int(port) > 0 and host in ("", "127.0.0.1", "localhost", "::1", "0.0.0.0"):
        probe_host = "127.0.0.1" if host in ("", "0.0.0.0") else host
        try:
            with socket.create_connection((probe_host, int(port)), timeout=0.5):
                reasons.append(f"dashboard web port {probe_host}:{int(port)} is listening")
        except OSError:
            pass
    return reasons


def _recent_heartbeat_age(target: Path, now: dt.datetime) -> int | None:
    if not target.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{target}?mode=ro", uri=True, timeout=2)
    except sqlite3.Error:
        return None
    try:
        row = conn.execute(
            "SELECT value FROM settings WHERE key='worker_heartbeat'").fetchone()
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    if not row or not row[0]:
        return None
    try:
        seen = dt.datetime.strptime(str(row[0]), config.UTC_FORMAT).replace(
            tzinfo=dt.timezone.utc)
    except ValueError:
        return None
    age = max(0, int((now - seen).total_seconds()))
    return age if age < int(config.HEARTBEAT_OK_SECONDS) else None


def restore_database(backup_path: str | Path, *, target: str | Path | None = None,
                     verify_only: bool = False, target_dir: str | Path | None = None,
                     now: dt.datetime | None = None, force: bool = False,
                     check_live: bool = True) -> dict:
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
    if check_live and not force:
        reasons = live_writers(target=target_path, now=moment)
        if reasons:
            raise RuntimeError(
                "refusing to restore while services appear live: " + "; ".join(reasons)
                + " - stop the web/worker services or pass --force")
    safety_copy = None
    if target_path.is_file():
        safety_dir = Path(target_dir or config.BACKUP_DIR)
        safety_dir.mkdir(parents=True, exist_ok=True)
        safety_copy = _unique_path(
            safety_dir, f"pre-restore-{moment.strftime('%Y%m%d-%H%M%S')}.db")
        _copy_online(target_path, safety_copy)
        validate_backup(safety_copy)
        _rotate_pattern(safety_dir, "pre-restore-*.db", config.PRE_RESTORE_KEEP)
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
    try:
        os.chmod(destination, 0o600)
    except OSError:
        pass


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
    return _rotate_pattern(directory, _BACKUP_GLOB, keep)


def _rotate_pattern(directory: Path, pattern: str, keep: int) -> int:
    keep = max(1, int(keep))
    try:
        backups = sorted(directory.glob(pattern),
                         key=lambda path: (path.stat().st_mtime_ns, path.name))
    except OSError:
        return 0
    removed = 0
    for stale in backups[:-keep]:
        try:
            stale.unlink()
            removed += 1
        except OSError:
            pass
    return removed
