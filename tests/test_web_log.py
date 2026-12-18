"""Structured web/security JSONL log: writing, redaction, rotation and best-effort writes."""
import json
import os
import pathlib
import stat
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import config
import web_log


def _records():
    path = pathlib.Path(config.WEB_LOG)
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


def test_emit_writes_jsonl_fields_and_tail_reads_newest_first():
    web_log.emit("login_failure", level="warn", status=401, ip="203.0.113.9",
                 message="bad credentials")
    web_log.emit("server_error", level="error", request_id="abcd1234", status=500)

    records = _records()
    assert records[0]["event"] == "login_failure"
    assert records[0]["level"] == "warn"
    assert records[0]["status"] == 401 and records[0]["ip"] == "203.0.113.9"
    assert records[0]["ts"].endswith("Z")
    assert web_log.tail(5)[0]["event"] == "server_error"
    assert web_log.tail(1)[0]["request_id"] == "abcd1234"


def test_emit_rotates_when_it_reaches_the_size_limit(monkeypatch):
    monkeypatch.setattr(config, "WEB_LOG_MAX_BYTES", 40)
    web_log.emit("first")
    web_log.emit("second")

    path = pathlib.Path(config.WEB_LOG)
    backup = path.with_name(path.name + ".1")
    assert backup.is_file()
    assert [item["event"] for item in _records()] == ["second"]
    previous = [json.loads(line) for line in backup.read_text(encoding="utf-8").splitlines()]
    assert [item["event"] for item in previous] == ["first"]


def test_emit_never_raises_when_the_log_cannot_be_written(monkeypatch):
    monkeypatch.setattr(config, "WEB_LOG", config.BACKUP_DIR)
    pathlib.Path(config.BACKUP_DIR).mkdir(parents=True, exist_ok=True)

    record = web_log.emit("login_failure", status=401)

    assert record["event"] == "login_failure"


def test_redact_removes_configured_secrets_and_caps_length(monkeypatch):
    monkeypatch.setattr(config, "WEB_SECRET_KEY", "super-secret-key-value")
    monkeypatch.setattr(config, "PASSWORD", "portal-password-value")

    cleaned = web_log.redact(
        "key=super-secret-key-value password=portal-password-value " + "x" * 9000)

    assert "super-secret-key-value" not in cleaned
    assert "portal-password-value" not in cleaned
    assert "***" in cleaned
    assert len(cleaned) <= 4000


def test_format_exception_includes_type_and_redacts(monkeypatch):
    monkeypatch.setattr(config, "WEB_SECRET_KEY", "exception-secret-value")
    try:
        raise RuntimeError("boom exception-secret-value")
    except RuntimeError as exc:
        text = web_log.format_exception(exc)

    assert "RuntimeError" in text and "boom" in text
    assert "exception-secret-value" not in text


@pytest.mark.skipif(os.name == "nt", reason="POSIX file mode bits")
def test_append_jsonl_keeps_files_owner_only(tmp_path):
    target = tmp_path / "audit.jsonl"

    config.append_jsonl(target, {"event": "x"})

    assert stat.S_IMODE(target.stat().st_mode) == 0o600
