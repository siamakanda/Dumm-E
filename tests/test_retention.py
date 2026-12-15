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
