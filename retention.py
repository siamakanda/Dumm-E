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

_PROTECTED_STATUSES = frozenset({
    "draft", "received", "needs_input", "ready_for_review", "approved", "scheduled",
    "active",
})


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


def plan_archived_task_cleanup(*, days: int | None = None, now: dt.datetime | None = None,
                               conn: sqlite3.Connection | None = None) -> dict:
    """List archived terminal tasks old enough to delete locally (never switch decks)."""
    days = int(config.ARCHIVED_TASK_RETENTION_DAYS if days is None else days)
    moment = now or dt.datetime.now(dt.timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=dt.timezone.utc)
    cutoff = (moment - dt.timedelta(days=days)).strftime(config.UTC_FORMAT)
    base = {"days": days, "cutoff": cutoff, "disabled": days <= 0, "jobs": [],
            "would_delete_jobs": 0, "would_delete_files": 0, "total_bytes": 0}
    if days <= 0:
        return base
    owned = conn is None
    active = conn or db.connect()
    try:
        jobs_rows = [dict(row) for row in active.execute(
            "SELECT j.id, j.status, j.archived_at, j.trunk_id, j.requested_deck_name,"
            " t.name AS trunk_name,"
            " (SELECT COUNT(*) FROM job_files f WHERE f.job_id = j.id) AS file_count"
            " FROM jobs j LEFT JOIN trunks t ON t.id = j.trunk_id"
            " WHERE j.archived_at IS NOT NULL AND j.archived_at <= ?"
            " AND j.status IN ('active', 'rolled_back')"
            " ORDER BY j.archived_at, j.id", (cutoff,)).fetchall()]
    finally:
        if owned:
            active.close()
    base["jobs"] = jobs_rows
    base["would_delete_jobs"] = len(jobs_rows)
    base["would_delete_files"] = sum(int(row.get("file_count") or 0) for row in jobs_rows)
    return base


def cleanup_archived_tasks(*, days: int | None = None, dry_run: bool = True,
                           now: dt.datetime | None = None,
                           conn: sqlite3.Connection | None = None,
                           actor: str = "cli") -> dict:
    """Delete old archived terminal tasks locally; shared files and switch decks are untouched."""
    import admin_audit
    import jobs
    import uploads

    moment = now or dt.datetime.now(dt.timezone.utc)
    plan = plan_archived_task_cleanup(days=days, now=moment, conn=conn)
    deleted_jobs: list[int] = []
    deleted_files: list[str] = []
    errors: list[dict] = []
    if not dry_run and not plan["disabled"]:
        owned = conn is None
        active = conn or db.connect()
        try:
            for item in plan["jobs"]:
                job_id = int(item["id"])
                current = active.execute(
                    "SELECT status, archived_at FROM jobs WHERE id=?", (job_id,)).fetchone()
                if (current is None or str(current[0]) not in ("active", "rolled_back")
                        or not current[1] or str(current[1]) > plan["cutoff"]):
                    continue
                try:
                    files = jobs.delete_job_rows(job_id, conn=active)
                    removed = uploads.cleanup_archived_files(
                        [row.get("path") for row in files])
                except Exception as exc:  # noqa: BLE001 - one bad row must not stop cleanup
                    errors.append({"job_id": job_id, "error": str(exc)})
                    continue
                deleted_jobs.append(job_id)
                deleted_files.extend(str(path) for path in removed)
                admin_audit.emit(
                    "archived_task_deleted", actor=actor, target_type="job", target_id=job_id,
                    job_id=job_id, from_status=item.get("status"),
                    trunk_id=item.get("trunk_id"), archived_at=item.get("archived_at"),
                    files=len(removed))
        finally:
            if owned:
                active.close()
    return {**plan, "dry_run": bool(dry_run), "deleted_jobs": deleted_jobs,
            "deleted_files": deleted_files, "errors": errors}


def plan_terminal_file_cleanup(*, days: int | None = None, now: dt.datetime | None = None,
                               archive_dir: str | Path | None = None,
                               conn: sqlite3.Connection | None = None) -> dict:
    """Plan removal of archived task files for finished (active/rolled-back) tasks.

    Only files inside ``ARCHIVE_DIR`` are candidates, and files still referenced by another job
    are skipped. Task rows, summaries, findings and audit events remain; only file rows are kept
    until cleanup actually removes the files.
    """
    days = int(config.ARCHIVE_FILE_RETENTION_DAYS if days is None else days)
    moment = now or dt.datetime.now(dt.timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=dt.timezone.utc)
    cutoff = (moment - dt.timedelta(days=max(0, days))).strftime(config.UTC_FORMAT)
    root = Path(archive_dir or config.ARCHIVE_DIR)
    base = {"days": days, "cutoff": cutoff, "root": str(root), "disabled": days <= 0,
            "jobs": [], "would_delete_jobs": 0, "would_delete_files": 0, "total_bytes": 0}
    if days <= 0:
        return base
    try:
        root_resolved = root.resolve()
    except OSError:
        root_resolved = root
    owned = conn is None
    active = conn or db.connect()
    try:
        jobs_rows = [dict(row) for row in active.execute(
            "SELECT j.id, j.status, j.updated_at, j.trunk_id, j.requested_deck_name,"
            " t.name AS trunk_name"
            " FROM jobs j LEFT JOIN trunks t ON t.id = j.trunk_id"
            " WHERE j.status IN ('active', 'rolled_back') AND j.updated_at <= ?"
            " ORDER BY j.id", (cutoff,)).fetchall()]
        candidates: list[dict] = []
        for job in jobs_rows:
            job_id = int(job["id"])
            files = []
            for row in active.execute(
                    "SELECT id, role, path, size_bytes FROM job_files WHERE job_id=?"
                    " ORDER BY id", (job_id,)):
                raw = row["path"]
                if not raw:
                    continue
                path = Path(str(raw))
                try:
                    resolved = path.resolve()
                    resolved.relative_to(root_resolved)
                except (OSError, ValueError):
                    continue
                if not path.is_file() or _referenced_by_other_job(active, job_id, str(raw)):
                    continue
                files.append({"path": str(raw), "role": row["role"],
                              "size_bytes": int(row["size_bytes"] or 0)})
            if not files:
                continue
            candidates.append({
                "job_id": job_id,
                "status": job["status"],
                "updated_at": job["updated_at"],
                "trunk_name": job.get("trunk_name"),
                "deck_name": job.get("requested_deck_name"),
                "files": files,
                "size_bytes": sum(item["size_bytes"] for item in files),
            })
    finally:
        if owned:
            active.close()
    base["jobs"] = candidates
    base["would_delete_jobs"] = len(candidates)
    base["would_delete_files"] = sum(len(item["files"]) for item in candidates)
    base["total_bytes"] = sum(item["size_bytes"] for item in candidates)
    return base


def cleanup_terminal_files(*, days: int | None = None, dry_run: bool = True,
                           now: dt.datetime | None = None,
                           archive_dir: str | Path | None = None,
                           conn: sqlite3.Connection | None = None,
                           actor: str = "system") -> dict:
    """Delete archived files of finished tasks after the retention window; metadata stays."""
    moment = now or dt.datetime.now(dt.timezone.utc)
    plan = plan_terminal_file_cleanup(days=days, now=moment, archive_dir=archive_dir, conn=conn)
    deleted_files: list[str] = []
    errors: list[dict] = []
    if not dry_run and not plan["disabled"]:
        root = Path(plan["root"])
        try:
            root_resolved = root.resolve()
        except OSError:
            root_resolved = root
        owned = conn is None
        active = conn or db.connect()
        try:
            for item in plan["jobs"]:
                job_id = int(item["job_id"])
                current = active.execute(
                    "SELECT status, updated_at FROM jobs WHERE id=?", (job_id,)).fetchone()
                if (current is None or str(current[0]) not in ("active", "rolled_back")
                        or str(current[1]) > plan["cutoff"]):
                    continue
                removed: list[str] = []
                for file_item in item["files"]:
                    raw = str(file_item["path"])
                    path = Path(raw)
                    try:
                        path.resolve().relative_to(root_resolved)
                    except (OSError, ValueError):
                        continue
                    if _referenced_by_other_job(active, job_id, raw):
                        continue
                    try:
                        path.unlink()
                    except FileNotFoundError:
                        pass
                    except OSError as exc:
                        errors.append({"path": raw, "error": str(exc)})
                        continue
                    deleted_files.append(raw)
                    removed.append(raw)
                if not removed:
                    continue
                placeholders = ",".join("?" * len(removed))
                with active:
                    active.execute(
                        f"DELETE FROM job_validation_findings WHERE job_id=?"
                        f" AND file_id IN (SELECT id FROM job_files WHERE job_id=?"
                        f" AND path IN ({placeholders}))",
                        [job_id, job_id, *removed])
                    active.execute(
                        f"DELETE FROM job_files WHERE job_id=? AND path IN ({placeholders})",
                        [job_id, *removed])
                    active.execute(
                        "INSERT INTO job_events"
                        " (job_id, ts, from_status, to_status, action, actor, details_json)"
                        " VALUES (?, ?, ?, ?, 'files_pruned', ?, ?)",
                        (job_id, moment.strftime(config.UTC_FORMAT),
                         str(current[0]), str(current[0]), actor,
                         json.dumps({"files": len(removed), "reason": "terminal_retention"})))
        finally:
            if owned:
                active.close()
        _remove_empty_dirs(root)
    return {**plan, "dry_run": bool(dry_run), "deleted_files": deleted_files,
            "errors": errors}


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
    files_by_job: dict[int, list[dict]] = {}
    file_refs: dict[str, set[int]] = {}
    for row in file_rows:
        job_id = int(row["job_id"])
        files_by_job.setdefault(job_id, []).append(row)
        raw = row.get("path")
        if not raw:
            continue
        file_refs.setdefault(str(raw), set()).add(job_id)
        try:
            file_refs.setdefault(str(Path(raw).resolve()), set()).add(job_id)
        except OSError:
            pass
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
            if job_id in newest or job.get("status") in _PROTECTED_STATUSES:
                protected_jobs.append({"job_id": job_id, "trunk_id": trunk_id,
                                       "status": job.get("status")})
                continue
            job_files = files_by_job.get(job_id, [])
            paths = [row["path"] for row in job_files if row.get("path")]
            inside = []
            for raw in paths:
                path = Path(raw)
                try:
                    resolved = path.resolve()
                    resolved.relative_to(root_resolved)
                except (OSError, ValueError):
                    inside = []
                    break
                referencing = set(file_refs.get(str(path), set()))
                referencing |= file_refs.get(str(resolved), set())
                if referencing - {job_id}:
                    continue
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
                        conn: sqlite3.Connection | None = None,
                        plan: dict | None = None) -> dict:
    plan = plan if plan is not None else plan_local_deck_cleanup(
        keep=keep, archive_dir=archive_dir, conn=conn)
    deleted_files: list[str] = []
    errors: list[dict] = []
    if not dry_run:
        owned = conn is None
        active = conn or db.connect()
        try:
            for item in plan["jobs"]:
                job_id = int(item["job_id"])
                current = active.execute(
                    "SELECT status FROM jobs WHERE id=?", (job_id,)).fetchone()
                if current is None or str(current[0]) in _PROTECTED_STATUSES:
                    continue
                removed: list[str] = []
                for raw in item["files"]:
                    if _referenced_by_other_job(active, job_id, raw):
                        continue
                    try:
                        Path(raw).unlink()
                    except OSError as exc:
                        errors.append({"path": raw, "error": str(exc)})
                        continue
                    deleted_files.append(raw)
                    removed.append(raw)
                if removed:
                    placeholders = ",".join("?" * len(removed))
                    with active:
                        active.execute(
                            f"DELETE FROM job_validation_findings WHERE job_id=?"
                            f" AND file_id IN (SELECT id FROM job_files WHERE job_id=?"
                            f" AND path IN ({placeholders}))",
                            [job_id, job_id, *removed])
                        active.execute(
                            f"DELETE FROM job_files WHERE job_id=? AND path IN ({placeholders})",
                            [job_id, *removed])
                        active.execute(
                            "INSERT INTO job_events"
                            " (job_id, ts, from_status, to_status, action, actor, details_json)"
                            " VALUES (?, ?, ?, ?, 'files_pruned', 'system', ?)",
                            (job_id,
                             dt.datetime.now(dt.timezone.utc).strftime(config.UTC_FORMAT),
                             str(current[0]), str(current[0]),
                             json.dumps({"files": len(removed)})))
        finally:
            if owned:
                active.close()
        _remove_empty_dirs(Path(plan["root"]))
    return {**plan, "dry_run": bool(dry_run), "deleted_files": deleted_files,
            "errors": errors}


def _referenced_by_other_job(conn: sqlite3.Connection, job_id: int, raw: str) -> bool:
    """Whether another job still references the same physical file (any path spelling)."""
    try:
        resolved = Path(raw).resolve()
    except OSError:
        resolved = None
    direct = conn.execute(
        "SELECT 1 FROM job_files WHERE job_id<>? AND path IN (?, ?) LIMIT 1",
        (job_id, str(raw), str(resolved) if resolved is not None else str(raw))).fetchone()
    if direct is not None:
        return True
    if resolved is None:
        return False
    try:
        rows = conn.execute(
            "SELECT path FROM job_files WHERE job_id<>? AND path IS NOT NULL",
            (job_id,)).fetchall()
    except sqlite3.OperationalError:
        return False
    for (other,) in rows:
        try:
            if Path(other).resolve() == resolved:
                return True
        except OSError:
            continue
    return False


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
