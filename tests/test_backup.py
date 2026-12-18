"""D8/M10: SQLite online backup, rotation, verified restore and CLI flags."""
import datetime as dt
import pathlib
import socket
import sqlite3
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import backup
import config
import dumm_e
import health
import jobs

UTC = dt.timezone.utc


def _seed_job(status="received"):
    return jobs.create_job(status=status)


def test_backup_writes_a_verified_snapshot_and_validates(tmp_path):
    _seed_job()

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


def test_restore_refuses_recent_heartbeat_and_listening_web_port(monkeypatch):
    _seed_job()
    snap = backup.backup_database(now=dt.datetime(2026, 12, 15, 3, 0, tzinfo=UTC))
    second = _seed_job(status="failed")
    health.write_heartbeat(now=dt.datetime.now(UTC).strftime(config.UTC_FORMAT))

    with pytest.raises(RuntimeError, match="worker heartbeat is recent"):
        backup.restore_database(snap, target_dir=config.BACKUP_DIR)
    assert jobs.get_job(second) is not None

    backup.restore_database(snap, target_dir=config.BACKUP_DIR, force=True)
    assert jobs.get_job(second) is None

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(1)
    port = sock.getsockname()[1]
    monkeypatch.setattr(config, "WEB_HOST", "127.0.0.1")
    monkeypatch.setattr(config, "WEB_PORT", port)
    try:
        with pytest.raises(RuntimeError, match="web port"):
            backup.restore_database(snap, target_dir=config.BACKUP_DIR)
        assert backup.restore_database(
            snap, target_dir=config.BACKUP_DIR, force=True)["integrity"] == "ok"
    finally:
        sock.close()


def test_pre_restore_safety_copies_are_rotated(monkeypatch):
    monkeypatch.setattr(config, "PRE_RESTORE_KEEP", 2)
    _seed_job()
    snap = backup.backup_database(now=dt.datetime(2026, 12, 15, 3, 0, tzinfo=UTC))

    for minute in range(4):
        backup.restore_database(
            snap, target_dir=config.BACKUP_DIR,
            now=dt.datetime(2026, 12, 15, 4, minute, tzinfo=UTC))

    safety = list(pathlib.Path(config.BACKUP_DIR).glob("pre-restore-*.db"))
    assert len(safety) == 2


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


def test_latest_backup_returns_newest_snapshot_and_missing_raises(tmp_path):
    _seed_job()
    directory = tmp_path / "latest"
    backup.backup_database(now=dt.datetime(2026, 12, 15, 3, 0, tzinfo=UTC),
                            target_dir=directory)
    second = backup.backup_database(now=dt.datetime(2026, 12, 15, 3, 1, tzinfo=UTC),
                                     target_dir=directory)

    assert backup.latest_backup(target_dir=directory) == second
    with pytest.raises(FileNotFoundError):
        backup.latest_backup(target_dir=tmp_path / "empty")


def test_cli_verify_latest_backup_and_failure_notifies(tmp_path, capsys, monkeypatch):
    import notify

    calls = []
    monkeypatch.setattr(notify, "send",
                        lambda event, message, **kw: calls.append((event, message)) or {})
    _seed_job()
    assert dumm_e.main(["--backup-db"]) == 0
    assert "backup written:" in capsys.readouterr().out

    assert dumm_e.main(["--verify-latest-backup"]) == 0
    assert "backup ok:" in capsys.readouterr().out
    assert calls == []

    newest = backup.latest_backup()
    newest.write_text("corrupt", encoding="utf-8")
    assert dumm_e.main(["--verify-latest-backup"]) == 2
    assert "not a valid" in capsys.readouterr().err
    assert calls and calls[-1][0] == "backup_failed"


def test_backup_audit_files_archives_jsonl_segments_and_rotates(tmp_path):
    import tarfile

    admin_audit_file = pathlib.Path(config.ADMIN_AUDIT)
    admin_audit_file.parent.mkdir(parents=True, exist_ok=True)
    admin_audit_file.write_text('{"event": "a"}\n', encoding="utf-8")
    admin_audit_file.with_name(admin_audit_file.name + ".1").write_text(
        '{"event": "old"}\n', encoding="utf-8")
    operations = pathlib.Path(config.OPERATIONS_LOG)
    operations.parent.mkdir(parents=True, exist_ok=True)
    operations.write_text('{"kind": "x"}\n', encoding="utf-8")
    directory = tmp_path / "audits"

    first = backup.backup_audit_files(
        now=dt.datetime(2026, 12, 18, 3, 0, tzinfo=UTC),
        target_dir=directory, keep=2)
    second = backup.backup_audit_files(
        now=dt.datetime(2026, 12, 18, 3, 1, tzinfo=UTC),
        target_dir=directory, keep=2)
    third = backup.backup_audit_files(
        now=dt.datetime(2026, 12, 18, 3, 2, tzinfo=UTC),
        target_dir=directory, keep=2)

    assert not first.exists()                          # rotated out (keep=2)
    assert second.is_file() and third.is_file()
    assert second.suffix == ".gz" and "dumm_e-audit-" in second.name
    with tarfile.open(third) as archive:
        names = set(archive.getnames())
    assert "admin_audit.jsonl" in names
    assert "admin_audit.jsonl.1" in names
    assert "operations.jsonl" in names


def test_backup_audit_files_returns_none_without_artifacts(tmp_path):
    assert backup.backup_audit_files(target_dir=tmp_path / "none",
                                     sources=[]) is None


def test_cli_backup_writes_audit_archive(capsys):
    import admin_audit

    _seed_job()
    admin_audit.emit("check", actor="admin")
    assert dumm_e.main(["--backup-db"]) == 0
    out = capsys.readouterr().out
    assert "audit backup written:" in out
    archives = list(pathlib.Path(config.BACKUP_DIR).glob("dumm_e-audit-*.tar.gz"))
    assert archives


def test_cli_backup_failure_notifies(monkeypatch):
    import notify

    calls = []
    monkeypatch.setattr(notify, "send",
                        lambda event, message, **kw: calls.append((event, message)) or {})
    monkeypatch.setattr(backup, "backup_database",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))

    assert dumm_e.main(["--backup-db"]) == 2
    assert calls and calls[-1][0] == "backup_failed"
    assert "disk full" in calls[-1][1]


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


def test_cli_restore_refuses_live_worker_unless_force(capsys):
    _seed_job()
    snap = backup.backup_database()
    second = _seed_job(status="failed")
    health.write_heartbeat(now=dt.datetime.now(UTC).strftime(config.UTC_FORMAT))

    assert dumm_e.main(["--restore-db", str(snap), "--yes"]) == 2
    error = capsys.readouterr().err
    assert "refusing to restore" in error and "heartbeat" in error
    assert jobs.get_job(second) is not None

    assert dumm_e.main(["--restore-db", str(snap), "--yes", "--force"]) == 0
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
