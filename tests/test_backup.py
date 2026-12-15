"""D8/M10: SQLite online backup, rotation, verified restore and CLI flags."""
import datetime as dt
import pathlib
import sqlite3
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import backup
import config
import dumm_e
import jobs

UTC = dt.timezone.utc


def _seed_job(status="received"):
    return jobs.create_job(status=status)


def test_backup_writes_a_verified_snapshot_and_validates(tmp_path):
    job_id = _seed_job()

    path = backup.backup_database(now=dt.datetime(2026, 12, 15, 3, 0, tzinfo=UTC))

    assert path.parent == pathlib.Path(config.BACKUP_DIR)
    assert path.name == "dumm_e-20261215-030000.db"
    info = backup.validate_backup(path)
    assert info["integrity"] == "ok"
    assert info["jobs"] == 1
    assert {"jobs", "job_events", "job_files", "settings"} <= set(info["tables"])
    assert not path.with_name(path.name + "-wal").exists()
    assert not path.with_name(path.name + "-shm").exists()


def test_restore_replaces_modified_data_and_keeps_a_safety_copy(tmp_path):
    first = _seed_job()
    snap = backup.backup_database(now=dt.datetime(2026, 12, 15, 3, 0, tzinfo=UTC))
    second = _seed_job(status="failed")
    assert jobs.get_job(second) is not None

    result = backup.restore_database(
        snap, target_dir=config.BACKUP_DIR,
        now=dt.datetime(2026, 12, 15, 4, 0, tzinfo=UTC))

    assert jobs.get_job(first) is not None
    assert jobs.get_job(second) is None
    safety = pathlib.Path(result["safety_copy"])
    assert safety.is_file()
    assert backup.validate_backup(safety)["jobs"] == 2
    assert result["integrity"] == "ok"


def test_verify_only_does_not_touch_the_target(tmp_path):
    _seed_job()
    snap = backup.backup_database()
    second = _seed_job(status="failed")

    info = backup.restore_database(snap, verify_only=True)

    assert info["verified"] is True
    assert jobs.get_job(second) is not None


def test_backup_rotation_keeps_the_newest_n(tmp_path):
    _seed_job()
    directory = tmp_path / "rotated"
    for minute in range(3):
        backup.backup_database(
            now=dt.datetime(2026, 12, 15, 3, minute, tzinfo=UTC),
            target_dir=directory, keep=2)

    names = sorted(path.name for path in directory.glob("dumm_e-*.db"))
    assert names == ["dumm_e-20261215-030100.db", "dumm_e-20261215-030200.db"]


def test_invalid_or_missing_backups_are_refused(tmp_path):
    _seed_job()
    garbage = tmp_path / "garbage.db"
    garbage.write_text("not a database", encoding="utf-8")
    with pytest.raises(ValueError):
        backup.validate_backup(garbage)
    with pytest.raises(ValueError):
        backup.restore_database(garbage)

    other = tmp_path / "other.db"
    conn = sqlite3.connect(other)
    conn.execute("CREATE TABLE unrelated (id INTEGER)")
    conn.commit()
    conn.close()
    with pytest.raises(ValueError, match="not a Dumm-E database"):
        backup.validate_backup(other)

    with pytest.raises(FileNotFoundError):
        backup.validate_backup(tmp_path / "missing.db")
    with pytest.raises(FileNotFoundError):
        backup.backup_database(source=tmp_path / "missing.db")


def test_cli_backup_verify_restore_roundtrip(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(dumm_e, "_is_interactive_conversion",
                        dumm_e._is_interactive_conversion)
    first = _seed_job()

    assert dumm_e.main(["--backup-db"]) == 0
    out = capsys.readouterr().out
    assert "backup written:" in out
    snapshot = next(pathlib.Path(config.BACKUP_DIR).glob("dumm_e-*.db"))

    assert dumm_e.main(["--verify-backup", str(snapshot)]) == 0
    assert "backup ok:" in capsys.readouterr().out

    second = _seed_job(status="failed")
    assert dumm_e.main(["--restore-db", str(snapshot)]) == 2
    assert "stop the web/worker" in capsys.readouterr().err
    assert jobs.get_job(second) is not None

    assert dumm_e.main(["--restore-db", str(snapshot), "--yes"]) == 0
    out = capsys.readouterr().out
    assert "restored:" in out and "safety copy:" in out
    assert jobs.get_job(first) is not None
    assert jobs.get_job(second) is None


def test_cli_backup_and_verify_failures_exit_2(capsys, monkeypatch):
    missing = pathlib.Path(config.ASSIGNMENTS_DB)
    monkeypatch.setattr(config, "ASSIGNMENTS_DB", missing.with_name("gone.db"))
    assert dumm_e.main(["--backup-db"]) == 2
    assert "database not found" in capsys.readouterr().err

    bad = missing.parent / "bad.db"
    bad.write_text("nope", encoding="utf-8")
    assert dumm_e.main(["--verify-backup", str(bad)]) == 2
    assert "backup" in capsys.readouterr().err.lower()


def test_backup_flags_are_not_conversion_runs():
    for argv in (["--backup-db"], ["--verify-backup", "x"],
                 ["--restore-db", "x", "--yes"]):
        assert dumm_e._is_interactive_conversion(dumm_e._parse_args(argv)) is False
