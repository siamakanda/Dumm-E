"""Append-only administrative audit JSONL (survives job-row deletion)."""
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import admin_audit
import config


def test_emit_writes_actor_target_and_details():
    admin_audit.emit("task_deleted", actor="admin", target_type="job", target_id=7,
                     job_id=7, details={"why": "test"})

    records = admin_audit.records()
    assert len(records) == 1
    item = records[0]
    assert item["event"] == "task_deleted"
    assert item["actor"] == "admin"
    assert item["target_type"] == "job" and item["target_id"] == 7
    assert item["details"] == {"why": "test"}
    assert item["ts"].endswith("Z")


def test_emit_never_raises_when_the_audit_cannot_be_written(monkeypatch):
    monkeypatch.setattr(config, "ADMIN_AUDIT", config.BACKUP_DIR)
    pathlib.Path(config.BACKUP_DIR).mkdir(parents=True, exist_ok=True)

    record = admin_audit.emit("x", actor="admin")

    assert record["event"] == "x"


def test_admin_audit_rotates_when_reaching_the_size_limit(monkeypatch):
    monkeypatch.setattr(config, "ADMIN_AUDIT_MAX_BYTES", 40)
    admin_audit.emit("first", actor="system")
    admin_audit.emit("second", actor="system")

    path = pathlib.Path(config.ADMIN_AUDIT)
    backup = path.with_name(path.name + ".1")
    assert backup.is_file()
    assert [item["event"] for item in admin_audit.records()] == ["first", "second"]
    assert [item["event"] for item in admin_audit.records(include_rotated=False)] == ["second"]
    previous = [json.loads(line) for line in backup.read_text(encoding="utf-8").splitlines()]
    assert [item["event"] for item in previous] == ["first"]


def test_admin_audit_keeps_multiple_rotated_segments(monkeypatch):
    monkeypatch.setattr(config, "ADMIN_AUDIT_MAX_BYTES", 40)
    monkeypatch.setattr(config, "ADMIN_AUDIT_ROTATIONS", 3)
    for name in ("one", "two", "three", "four"):
        admin_audit.emit(name, actor="system")

    path = pathlib.Path(config.ADMIN_AUDIT)
    assert path.with_name(path.name + ".3").is_file()
    assert [item["event"] for item in admin_audit.records()] == [
        "one", "two", "three", "four"]


def test_records_skips_corrupt_lines_and_missing_file(tmp_path, monkeypatch):
    path = tmp_path / "admin.jsonl"
    path.write_text('{"event": "a"}\nnot json\n{"event": "b"}\n', encoding="utf-8")
    monkeypatch.setattr(config, "ADMIN_AUDIT", path)

    assert [item["event"] for item in admin_audit.records()] == ["a", "b"]
    monkeypatch.setattr(config, "ADMIN_AUDIT", tmp_path / "missing.jsonl")
    assert admin_audit.records() == []
