"""Upload validation, streaming hash, archiving and duplicate detection."""
import hashlib
import io
import pathlib
import sys
import datetime as dt

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import config
import jobs
import uploads


def test_validate_filename_allows_supported_extensions():
    assert uploads.validate_filename("deck.csv") == "deck.csv"
    assert uploads.validate_filename("DECK.XLSX") == "DECK.XLSX"
    assert uploads.validate_filename("deck.zip") == "deck.zip"
    for bad in ("deck.exe", "deck.old.xls", "", ".."):
        with pytest.raises(uploads.UploadError):
            uploads.validate_filename(bad)


def test_safe_name_strips_paths_and_unsafe_characters():
    assert uploads.safe_name("../weird name?.csv") == "weird_name_.csv"
    assert uploads.safe_name("ok-file_1.csv") == "ok-file_1.csv"


def test_archive_path_uses_year_month_and_sha_prefix(tmp_path):
    sha = "a" * 64
    when = dt.datetime(2026, 12, 15, tzinfo=dt.timezone.utc)

    path = uploads.archive_path(sha, "deck.csv", when=when)

    assert path == tmp_path / "archive" / "2026" / "12" / f"{'a' * 16}_deck.csv"


def test_copy_limited_hashes_and_rejects_oversize(tmp_path):
    data = b"hello world"
    dest = tmp_path / "out.csv"

    sha, size = uploads.copy_limited(io.BytesIO(data), dest, max_bytes=100)

    assert sha == hashlib.sha256(data).hexdigest()
    assert size == len(data)
    assert dest.read_bytes() == data

    big = tmp_path / "big.csv"
    with pytest.raises(uploads.UploadError, match="larger than"):
        uploads.copy_limited(io.BytesIO(b"x" * 11), big, max_bytes=10)
    assert not big.exists()


def test_copy_limited_rejects_empty(tmp_path):
    dest = tmp_path / "empty.csv"
    with pytest.raises(uploads.UploadError, match="empty"):
        uploads.copy_limited(io.BytesIO(b""), dest, max_bytes=10)
    assert not dest.exists()


def test_stage_then_commit_moves_into_archive(tmp_path):
    staging = tmp_path / "staging"
    data = b"Prefix,Inter Rate,Intra Rate\n1201200,0.001,0.001\n"
    staged = uploads.stage_upload(io.BytesIO(data), "deck.csv",
                                  staging_dir=staging, max_bytes=1024)

    final = uploads.commit(staged, when=dt.datetime(2026, 12, 15, tzinfo=dt.timezone.utc))

    assert final.is_file()
    assert final.read_bytes() == data
    assert not staged.temp_path.exists()
    assert final.is_relative_to(pathlib.Path(config.ARCHIVE_DIR))
    assert staged.sha256[:16] in final.name


def test_commit_reuses_an_identical_archived_file(tmp_path):
    staging = tmp_path / "staging"
    when = dt.datetime(2026, 12, 15, tzinfo=dt.timezone.utc)
    first = uploads.stage_upload(io.BytesIO(b"abc"), "deck.csv",
                                 staging_dir=staging, max_bytes=100)
    final = uploads.commit(first, when=when)

    again = uploads.stage_upload(io.BytesIO(b"abc"), "deck.csv",
                                 staging_dir=staging, max_bytes=100)
    same = uploads.commit(again, when=when)

    assert same == final
    assert not again.temp_path.exists()


def test_remove_unreferenced_deletes_only_orphans(tmp_path):
    used = tmp_path / "used.csv"
    used.write_text("a", encoding="utf-8")
    orphan = tmp_path / "orphan.csv"
    orphan.write_text("b", encoding="utf-8")
    job_id = jobs.create_job()
    jobs.add_file(job_id, role="original", path=str(used), sha256="x",
                  size_bytes=1, original_name="used.csv")

    removed = uploads.remove_unreferenced([used, orphan])

    assert removed == [orphan]
    assert used.exists() and not orphan.exists()


def test_remove_unreferenced_ignores_missing_files(tmp_path):
    missing = tmp_path / "gone.csv"

    assert uploads.remove_unreferenced([missing, None]) == []


def test_find_duplicates_ignores_failed_jobs():
    job_id = jobs.create_job()
    conn = jobs.db.connect()
    try:
        jobs.add_file(job_id, role="original", path="/x", sha256="abc", size_bytes=1,
                      original_name="a.csv", conn=conn)
    finally:
        conn.close()

    assert uploads.find_duplicates(["abc"]) == {"abc": job_id}

    conn = jobs.db.connect()
    try:
        jobs.transition(job_id, "failed", action="test", failure_reason="x", conn=conn)
    finally:
        conn.close()

    assert uploads.find_duplicates(["abc"]) == {}


def test_cleanup_pending_uploads_removes_only_expired_staging(tmp_path):
    import os
    import time
    import uploads

    root = tmp_path / "upload_pending"
    old = root / "old-token"
    fresh = root / "fresh-token"
    old.mkdir(parents=True)
    fresh.mkdir()
    (old / "manifest.json").write_text("{}", encoding="utf-8")
    (fresh / "manifest.json").write_text("{}", encoding="utf-8")
    old_time = time.time() - 7200
    os.utime(old, (old_time, old_time))

    removed = uploads.cleanup_pending_uploads(root=root, max_age_seconds=3600)

    assert removed == 1
    assert not old.exists()
    assert fresh.exists()


def test_pending_root_sits_beside_the_archive(tmp_path, monkeypatch):
    import config
    import uploads

    monkeypatch.setattr(config, "ARCHIVE_DIR", tmp_path / "archive")
    assert uploads.pending_root() == tmp_path / "upload_pending"
