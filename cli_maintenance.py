"""CLI maintenance commands: database backups, restores and retention cleanups.

Moved out of ``dumm_e.py`` so the entrypoint stays a thin dispatcher. Each command prints its
own result and returns the CLI exit code; heavy modules (backup, retention, deck_retention) are
imported lazily inside the command so the rest of the CLI stays fast.
"""
from __future__ import annotations

import sqlite3

from ui import console


def _backup_db() -> int:
    import backup
    import notify

    try:
        path = backup.backup_database()
        audit_path = backup.backup_audit_files()
    except (OSError, ValueError, sqlite3.Error) as exc:
        notify.send("backup_failed", f"Database backup failed: {exc}",
                    details={"error": str(exc)})
        console.error(str(exc))
        return 2
    print(f"backup written: {path}")
    if audit_path is not None:
        print(f"audit backup written: {audit_path}")
    return 0


def _verify_backup(path: str) -> int:
    import backup
    import notify

    try:
        info = backup.validate_backup(path)
    except (OSError, ValueError, sqlite3.Error) as exc:
        notify.send("backup_failed", f"Backup verification failed for {path}: {exc}",
                    details={"path": str(path), "error": str(exc)})
        console.error(str(exc))
        return 2
    print(f"backup ok: {info['path']} ({info['jobs']} job(s), "
          f"{info['assignments']} assignment(s))")
    return 0


def _verify_latest_backup() -> int:
    import backup
    import notify

    try:
        path = backup.latest_backup()
        info = backup.validate_backup(path)
    except (OSError, ValueError, sqlite3.Error) as exc:
        notify.send("backup_failed", f"Latest backup verification failed: {exc}",
                    details={"error": str(exc)})
        console.error(str(exc))
        return 2
    print(f"backup ok: {info['path']} ({info['jobs']} job(s), "
          f"{info['assignments']} assignment(s))")
    return 0


def _restore_db(path: str, *, confirmed: bool, force: bool = False) -> int:
    import backup

    if not confirmed:
        console.error("restoring replaces the live database; stop the web/worker services "
                      "first and pass --yes")
        return 2
    try:
        result = backup.restore_database(path, force=force)
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        console.error(str(exc))
        return 2
    print(f"restored: {result['restored']} (from {result['backup']}, "
          f"{result['jobs']} job(s), {result['assignments']} assignment(s))")
    if result.get("safety_copy"):
        print(f"safety copy: {result['safety_copy']}")
    return 0


def _cleanup_archive(*, apply: bool) -> int:
    import retention

    try:
        result = retention.cleanup_archive(dry_run=not apply)
    except (OSError, sqlite3.Error) as exc:
        console.error(str(exc))
        return 2
    verb = "deleted" if apply else "would delete"
    print(f"archive cleanup ({'applied' if apply else 'dry-run'}): "
          f"{result['would_delete']} unreferenced file(s), {result['total_bytes']} bytes "
          f"older than {result['days']} days (cutoff {result['cutoff']})")
    for item in result["files"]:
        print(f"  {verb}: {item['path']} ({item['size_bytes']} bytes, {item['modified_at']})")
    for error in result["errors"]:
        console.error(f"could not delete {error['path']}: {error['error']}")
    if not apply and result["would_delete"]:
        print("pass --yes to delete these unreferenced files")
    return 1 if result["errors"] else 0


def _cleanup_archived_tasks(*, apply: bool) -> int:
    import retention

    try:
        result = retention.cleanup_archived_tasks(dry_run=not apply)
    except (OSError, sqlite3.Error) as exc:
        console.error(str(exc))
        return 2
    if result["disabled"]:
        print("archived task cleanup is disabled (ARCHIVED_TASK_RETENTION_DAYS=0)")
        return 0
    verb = "deleted" if apply else "would delete"
    print(f"archived task cleanup ({'applied' if apply else 'dry-run'}): "
          f"{result['would_delete_jobs']} task(s), {result['would_delete_files']} file(s) "
          f"archived before {result['cutoff']}")
    for item in result["jobs"]:
        print(f"  {verb}: task #{item['id']} ({item['status']}, archived {item['archived_at']})")
    for error in result["errors"]:
        console.error(f"could not delete task #{error['job_id']}: {error['error']}")
    if not apply and result["would_delete_jobs"]:
        print("pass --yes to delete these archived tasks locally (switch decks are untouched)")
    return 1 if result["errors"] else 0


def _cleanup_terminal_files(*, apply: bool) -> int:
    import retention

    try:
        result = retention.cleanup_terminal_files(dry_run=not apply)
    except (OSError, sqlite3.Error) as exc:
        console.error(str(exc))
        return 2
    if result["disabled"]:
        print("terminal archive file cleanup is disabled (ARCHIVE_FILE_RETENTION_DAYS=0)")
        return 0
    verb = "deleted" if apply else "would delete"
    print(f"terminal archive file cleanup ({'applied' if apply else 'dry-run'}): "
          f"{result['would_delete_files']} file(s) from {result['would_delete_jobs']} task(s), "
          f"{result['total_bytes']} bytes older than {result['days']} days "
          f"(cutoff {result['cutoff']})")
    for item in result["jobs"]:
        print(f"  {verb}: task #{item['job_id']} ({item['status']}, {len(item['files'])} file(s))")
        for file_item in item["files"]:
            print(f"    {file_item['path']} ({file_item['size_bytes']} bytes)")
    for error in result["errors"]:
        console.error(f"could not delete {error['path']}: {error['error']}")
    if not apply and result["would_delete_files"]:
        print("pass --yes to delete these archived files "
              "(task rows, summaries and audit history stay)")
    return 1 if result["errors"] else 0


def _prune_decks(*, apply: bool) -> int:
    import deck_retention
    import retention
    from portal import Portal

    try:
        local_plan = retention.plan_local_deck_cleanup()
    except (OSError, sqlite3.Error) as exc:
        console.error(str(exc))
        return 2
    try:
        with Portal() as portal:
            switch_plan = deck_retention.plan_deck_prune(portal)
            mode = "applied" if apply else "dry-run"
            print(f"switch deck retention ({mode}, keep newest "
                  f"{switch_plan['keep_per_trunk']} per trunk + assigned/protected):")
            print(f"  delete {len(switch_plan['delete'])} deck(s), "
                  f"keep {len(switch_plan['kept'])}, skip {len(switch_plan['skipped'])}")
            for item in switch_plan["delete"]:
                print(f"  {'deleted' if apply else 'would delete'}: deck #{item['deck_id']} "
                      f"'{item['name']}' on {item['trunk_name']} ({item['reason']})")
            for item in switch_plan["skipped"]:
                print(f"  skipped: deck #{item['deck_id']} '{item.get('name')}' ({item['reason']})")
            switch_result = (deck_retention.apply_deck_prune(portal, switch_plan)
                             if apply else {"deleted": [], "refused": [], "errors": []})
    except Exception as exc:  # noqa: BLE001 - portal/network failures abort cleanly
        console.error(str(exc))
        return 2
    print(f"local deck archive retention ({'applied' if apply else 'dry-run'}, keep newest "
          f"{local_plan['keep_per_trunk']} deck job(s) per trunk + non-terminal jobs):")
    print(f"  {'delete' if apply else 'would clean'} {local_plan['would_delete_jobs']} job(s), "
          f"{local_plan['would_delete_files']} file(s), {local_plan['total_bytes']} bytes")
    for item in local_plan["jobs"]:
        print(f"  {'deleted' if apply else 'would delete'} job #{item['job_id']} "
              f"'{item.get('deck_name') or '—'}' on {item.get('trunk_name') or item['trunk_id']} "
              f"({len(item['files'])} file(s), {item['size_bytes']} bytes)")
    local_result = (retention.cleanup_local_decks(dry_run=False, plan=local_plan)
                    if apply else {"errors": [], "deleted_files": []})
    if not apply:
        print("dry-run only; pass --yes to delete these older switch decks and local files")
    for error in switch_result.get("errors", []):
        console.error(f"switch delete failed for deck {error['deck_id']}: {error['error']}")
    for item in switch_result.get("refused", []):
        print(f"  refused: deck #{item['deck_id']} ({item['reason']})")
    for error in local_result.get("errors", []):
        console.error(f"local cleanup failed for {error['path']}: {error['error']}")
    return 1 if (switch_result.get("errors") or local_result.get("errors")) else 0

