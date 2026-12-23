"""Archive retention: only unreferenced old files are removed; dry-run and CLI apply."""
import datetime as dt
import os
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import config
import dumm_e
import jobs
import retention

UTC = dt.timezone.utc


def _make_file(path: pathlib.Path, mtime: float, content=b"x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    os.utime(path, (mtime, mtime))
    return path


def test_plan_and_cleanup_keep_referenced_and_recent_files():
    now = dt.datetime(2026, 12, 15, tzinfo=UTC)
    old = (now - dt.timedelta(days=40)).timestamp()
    recent = (now - dt.timedelta(days=5)).timestamp()
    root = pathlib.Path(config.ARCHIVE_DIR) / "2026" / "01"
    referenced = _make_file(root / "referenced.csv", old)
    orphan = _make_file(root / "orphan.csv", old)
    recent_file = _make_file(root / "recent.csv", recent)
    job_id = jobs.create_job()
    jobs.add_file(job_id, role="original", path=str(referenced), sha256="x" * 64,
                  size_bytes=1, original_name="referenced.csv")

    plan = retention.plan_archive_cleanup(days=30, now=now)

    assert [item["path"] for item in plan["files"]] == [str(orphan)]
    assert plan["total_bytes"] == 1

    dry = retention.cleanup_archive(days=30, dry_run=True, now=now)
    assert dry["would_delete"] == 1 and dry["deleted"] == []
    assert orphan.exists()

    applied = retention.cleanup_archive(days=30, dry_run=False, now=now)
    assert applied["deleted"] == [str(orphan)]
    assert not orphan.exists()
    assert referenced.exists() and recent_file.exists()


def test_cli_cleanup_archive_dry_run_and_apply(capsys):
    now = dt.datetime.now(UTC)
    old = (now - dt.timedelta(days=900)).timestamp()
    orphan = _make_file(pathlib.Path(config.ARCHIVE_DIR) / "old.csv", old)

    assert dumm_e.main(["--cleanup-archive"]) == 0
    out = capsys.readouterr().out
    assert "dry-run" in out and "would delete:" in out and "old.csv" in out
    assert orphan.exists()

    assert dumm_e.main(["--cleanup-archive", "--yes"]) == 0
    out = capsys.readouterr().out
    assert "applied" in out and "deleted:" in out
    assert not orphan.exists()
    assert dumm_e._is_interactive_conversion(
        dumm_e._parse_args(["--cleanup-archive"])) is False


def test_archived_terminal_task_cleanup_keeps_dry_run_and_removes_local_files():
    now = dt.datetime(2026, 12, 31, tzinfo=UTC)
    archived_at = "2026-01-01T00:00:00Z"
    job_id = jobs.create_job(status="active")
    jobs.update_job_fields(job_id, archived_at=archived_at)
    path = _make_file(pathlib.Path(config.ARCHIVE_DIR) / "old-deck.csv",
                      (now - dt.timedelta(days=365)).timestamp())
    jobs.add_file(job_id, role="original", path=str(path), sha256="y" * 64,
                  size_bytes=1, original_name="old-deck.csv")

    plan = retention.plan_archived_task_cleanup(days=30, now=now)
    assert [row["id"] for row in plan["jobs"]] == [job_id]
    assert plan["would_delete_files"] == 1

    dry = retention.cleanup_archived_tasks(days=30, dry_run=True, now=now)
    assert dry["deleted_jobs"] == [] and jobs.get_job(job_id) is not None
    assert path.exists()

    applied = retention.cleanup_archived_tasks(days=30, dry_run=False, now=now)
    assert applied["deleted_jobs"] == [job_id]
    assert jobs.get_job(job_id) is None
    assert not path.exists()


def test_archived_task_cleanup_keeps_recent_unarchived_and_active_files():
    now = dt.datetime(2026, 12, 31, tzinfo=UTC)
    recent = jobs.create_job(status="active")
    jobs.update_job_fields(recent, archived_at="2026-12-20T00:00:00Z")
    unarchived = jobs.create_job(status="active")
    failed = jobs.create_job(status="failed")
    jobs.update_job_fields(failed, archived_at="2026-01-01T00:00:00Z")

    plan = retention.plan_archived_task_cleanup(days=30, now=now)

    assert plan["jobs"] == []
    assert jobs.get_job(recent) is not None
    assert jobs.get_job(unarchived) is not None
    assert jobs.get_job(failed) is not None


def test_archived_task_cleanup_can_be_disabled_and_has_a_cli(capsys):
    now = dt.datetime.now(UTC)
    old = (now - dt.timedelta(days=900)).strftime("%Y-%m-%dT%H:%M:%SZ")
    job_id = jobs.create_job(status="rolled_back")
    jobs.update_job_fields(job_id, archived_at=old)

    assert retention.plan_archived_task_cleanup(days=0, now=now)["disabled"] is True
    assert dumm_e.main(["--cleanup-archived-tasks"]) == 0
    out = capsys.readouterr().out
    assert "dry-run" in out and f"#{job_id}" in out
    assert jobs.get_job(job_id) is not None

    assert dumm_e.main(["--cleanup-archived-tasks", "--yes"]) == 0
    assert jobs.get_job(job_id) is None
    assert dumm_e._is_interactive_conversion(
        dumm_e._parse_args(["--cleanup-archived-tasks"])) is False


def _age_job(job_id, stamp):
    import db
    conn = db.connect()
    try:
        with conn:
            conn.execute("UPDATE jobs SET updated_at=? WHERE id=?", (stamp, job_id))
    finally:
        conn.close()


def test_terminal_file_cleanup_removes_only_old_unshared_archive_files():
    now = dt.datetime(2026, 12, 31, tzinfo=UTC)
    old_job = jobs.create_job(status="active")
    _age_job(old_job, "2026-01-01T00:00:00Z")
    owner = jobs.create_job(status="active")
    _age_job(owner, "2026-01-01T00:00:00Z")
    recent = jobs.create_job(status="active")
    _age_job(recent, "2026-12-25T00:00:00Z")
    scheduled = jobs.create_job(status="scheduled")
    _age_job(scheduled, "2026-01-01T00:00:00Z")
    root = pathlib.Path(config.ARCHIVE_DIR) / "2026" / "12"
    old_file = _make_file(root / "old.csv", now.timestamp())
    shared = _make_file(root / "shared.csv", now.timestamp())
    recent_file = _make_file(root / "recent.csv", now.timestamp())
    scheduled_file = _make_file(root / "scheduled.csv", now.timestamp())
    outside = _make_file(pathlib.Path(config.STATE_FILE).parent / "outside.csv", now.timestamp())
    for job_id, path in ((old_job, old_file), (old_job, shared), (old_job, outside),
                         (owner, shared), (recent, recent_file), (scheduled, scheduled_file)):
        jobs.add_file(job_id, role="original", path=str(path), sha256="z" * 64,
                      size_bytes=1, original_name=path.name)

    plan = retention.plan_terminal_file_cleanup(days=14, now=now)

    assert [row["job_id"] for row in plan["jobs"]] == [old_job]
    assert [item["path"] for item in plan["jobs"][0]["files"]] == [str(old_file)]

    dry = retention.cleanup_terminal_files(days=14, dry_run=True, now=now)
    assert dry["deleted_files"] == [] and old_file.exists()

    applied = retention.cleanup_terminal_files(days=14, dry_run=False, now=now)
    assert applied["deleted_files"] == [str(old_file)]
    assert not old_file.exists()
    assert shared.exists() and recent_file.exists() and scheduled_file.exists()
    assert outside.exists()
    remaining = {row["path"] for row in jobs.list_files(old_job)}
    assert remaining == {str(shared), str(outside)}
    actions = [event["action"] for event in jobs.events_for(old_job)]
    assert "files_pruned" in actions
    assert jobs.get_job(old_job)["status"] == "active"


def test_terminal_file_cleanup_disabled_and_cli(capsys):
    now = dt.datetime.now(UTC)
    job_id = jobs.create_job(status="rolled_back")
    _age_job(job_id, "2026-01-01T00:00:00Z")
    path = _make_file(pathlib.Path(config.ARCHIVE_DIR) / "old-cli.csv", now.timestamp())
    jobs.add_file(job_id, role="original", path=str(path), sha256="q" * 64,
                  size_bytes=1, original_name="old-cli.csv")

    assert retention.plan_terminal_file_cleanup(days=0, now=now)["disabled"] is True
    assert dumm_e.main(["--cleanup-terminal-files"]) == 0
    out = capsys.readouterr().out
    assert "dry-run" in out and "old-cli.csv" in out
    assert path.exists()

    assert dumm_e.main(["--cleanup-terminal-files", "--yes"]) == 0
    assert not path.exists()
    assert jobs.get_job(job_id) is not None
