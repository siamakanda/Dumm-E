"""Conservative archive cleanup: only unreferenced files older than retention are removed.

Files referenced by any ``job_files`` row (inbox archives, converted CSVs) are never touched.
"""
from __future__ import annotations

import datetime as dt
import json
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


def plan_local_deck_cleanup(*, keep: int | None = None,
                            archive_dir: str | Path | None = None,
                            conn: sqlite3.Connection | None = None) -> dict:
    """Plan local archive pruning: per trunk keep newest N deck jobs + non-terminal jobs."""
    keep = int(config.DECK_KEEP_PER_TRUNK if keep is None else keep)
    root = Path(archive_dir or config.ARCHIVE_DIR)
    owned = conn is None
    active = conn or db.connect()
    try:
        jobs_rows = [dict(row) for row in active.execute(
            "SELECT j.id, j.trunk_id, j.status, j.requested_deck_name, j.created_at,"
            " j.switch_deck_id, t.name AS trunk_name"
            " FROM jobs j LEFT JOIN trunks t ON t.id = j.trunk_id"
            " ORDER BY j.trunk_id, j.created_at, j.id").fetchall()]
        file_rows = [dict(row) for row in active.execute(
            "SELECT job_id, id, role, path FROM job_files ORDER BY id").fetchall()]
    finally:
        if owned:
            active.close()
    protected_statuses = {
        "draft", "received", "needs_input", "ready_for_review", "approved", "scheduled",
        "active",
    }
    files_by_job: dict[int, list[dict]] = {}
    for row in file_rows:
        files_by_job.setdefault(int(row["job_id"]), []).append(row)
    by_trunk: dict[int, list[dict]] = {}
    for job in jobs_rows:
        if job.get("trunk_id") is None:
            continue
        by_trunk.setdefault(int(job["trunk_id"]), []).append(job)
    candidates: list[dict] = []
    protected_jobs: list[dict] = []
    try:
        root_resolved = root.resolve()
    except OSError:
        root_resolved = root
    for trunk_id, trunk_jobs in sorted(by_trunk.items()):
        ordered = sorted(trunk_jobs, key=lambda j: (j.get("created_at") or "", j["id"]),
                         reverse=True)
        newest = {int(job["id"]) for job in ordered[:keep]}
        for job in ordered:
            job_id = int(job["id"])
            if job_id in newest or job.get("status") in protected_statuses:
                protected_jobs.append({"job_id": job_id, "trunk_id": trunk_id,
                                       "status": job.get("status")})
                continue
            job_files = files_by_job.get(job_id, [])
            paths = [row["path"] for row in job_files if row.get("path")]
            inside = []
            for raw in paths:
                path = Path(raw)
                try:
                    path.resolve().relative_to(root_resolved)
                except (OSError, ValueError):
                    inside = []
                    break
                if path.is_file():
                    inside.append(path)
            if not inside:
                continue
            candidates.append({
                "job_id": job_id,
                "trunk_id": trunk_id,
                "trunk_name": job.get("trunk_name"),
                "status": job.get("status"),
                "deck_name": job.get("requested_deck_name"),
                "created_at": job.get("created_at"),
                "files": [str(path) for path in inside],
                "size_bytes": sum(path.stat().st_size for path in inside),
            })
    return {
        "keep_per_trunk": keep,
        "root": str(root),
        "jobs": candidates,
        "would_delete_jobs": len(candidates),
        "would_delete_files": sum(len(item["files"]) for item in candidates),
        "total_bytes": sum(item["size_bytes"] for item in candidates),
        "protected_jobs": protected_jobs,
    }


def cleanup_local_decks(*, keep: int | None = None, dry_run: bool = True,
                        archive_dir: str | Path | None = None,
                        conn: sqlite3.Connection | None = None) -> dict:
    plan = plan_local_deck_cleanup(keep=keep, archive_dir=archive_dir, conn=conn)
    deleted_files: list[str] = []
    errors: list[dict] = []
    if not dry_run:
        owned = conn is None
        active = conn or db.connect()
        try:
            for item in plan["jobs"]:
                removed = 0
                for raw in item["files"]:
                    try:
                        Path(raw).unlink()
                        deleted_files.append(raw)
                        removed += 1
                    except OSError as exc:
                        errors.append({"path": raw, "error": str(exc)})
                if removed:
                    job_id = int(item["job_id"])
                    placeholders = ",".join("?" * len(item["files"]))
                    with active:
                        active.execute(
                            f"DELETE FROM job_validation_findings WHERE job_id=?"
                            f" AND file_id IN (SELECT id FROM job_files WHERE job_id=?"
                            f" AND path IN ({placeholders}))",
                            [job_id, job_id, *item["files"]])
                        active.execute(
                            f"DELETE FROM job_files WHERE job_id=? AND path IN ({placeholders})",
                            [job_id, *item["files"]])
                        active.execute(
                            "INSERT INTO job_events"
                            " (job_id, ts, from_status, to_status, action, actor, details_json)"
                            " VALUES (?, ?, ?, ?, 'files_pruned', 'system', ?)",
                            (job_id,
                             dt.datetime.now(dt.timezone.utc).strftime(config.UTC_FORMAT),
                             item["status"], item["status"],
                             json.dumps({"files": removed})))
        finally:
            if owned:
                active.close()
        _remove_empty_dirs(Path(plan["root"]))
    return {**plan, "dry_run": bool(dry_run), "deleted_files": deleted_files,
            "errors": errors}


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
