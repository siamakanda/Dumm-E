"""Test-wide guards: keep the suite offline and out of the real data/ directory."""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import pytest

import config
import diff_runner

# The dashboard refuses to start without a session secret (missing key = forgeable cookie).
# Set a deterministic test value before any test module imports webapp.app's module-level app.
config.WEB_SECRET_KEY = "test-secret-key"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    # Active-deck row cache is process-global; never carry it between tests.
    diff_runner.clear_cache()
    # Console/TTY tests assert escape output; a NO_COLOR/DUMME_PLAIN inherited from the shell
    # must not silently disable it for the whole suite.
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("DUMME_PLAIN", raising=False)
    # Deck responses must never land in the real data/ dir during tests.
    monkeypatch.setattr(config, "DECK_RESPONSES", tmp_path / "deck_responses.jsonl")
    # An empty drop folder, so tests never pick up real inbox files.
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    monkeypatch.setattr(config, "INBOX_DIR", inbox)
    # Converted output follows the temp inbox (inbox/converted).
    converted = inbox / "converted"
    converted.mkdir()
    monkeypatch.setattr(config, "CONVERTED_DIR", converted)
    # Uploaded originals are archived into inbox/processed/.
    processed = inbox / "processed"
    processed.mkdir()
    monkeypatch.setattr(config, "PROCESSED_DIR", processed)
    # The assignment queue and its audit log must never touch the real data/ dir.
    monkeypatch.setattr(config, "ASSIGNMENTS_DB", tmp_path / "dumm_e.db")
    monkeypatch.setattr(config, "ASSIGNMENTS_AUDIT", tmp_path / "assignments.jsonl")
    # The create-deck intent log lives beside the queue, never in the real data/ dir.
    monkeypatch.setattr(config, "OPERATIONS_LOG", tmp_path / "operations.jsonl")
    monkeypatch.setattr(config, "EXPORTS_DIR", tmp_path / "exports")
    monkeypatch.setattr(config, "ARCHIVE_DIR", tmp_path / "archive")
    # UI state and credentials must never touch the real files.
    monkeypatch.setattr(config, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(config, "SESSION_LOCK", tmp_path / "session.lock")
    monkeypatch.setattr(config, "WORKER_LOCK", tmp_path / "worker.lock")
    monkeypatch.setattr(config, "ENV_FILE", tmp_path / ".env")
    # D8 hardening: backups, structured logs and notifications stay offline/temp.
    monkeypatch.setattr(config, "BACKUP_DIR", tmp_path / "backups")
    monkeypatch.setattr(config, "WORKER_LOG", tmp_path / "logs" / "worker.jsonl")
    monkeypatch.setattr(config, "WEB_LOG", tmp_path / "logs" / "web.jsonl")
    monkeypatch.setattr(config, "WEB_LOG_MAX_BYTES", 5242880)
    monkeypatch.setattr(config, "WEB_LOG_ROTATIONS", 3)
    monkeypatch.setattr(config, "ADMIN_AUDIT", tmp_path / "admin_audit.jsonl")
    monkeypatch.setattr(config, "ADMIN_AUDIT_MAX_BYTES", 5242880)
    monkeypatch.setattr(config, "ADMIN_AUDIT_ROTATIONS", 3)
    monkeypatch.setattr(config, "DIFF_CACHE_DIR", tmp_path / "diff_cache")
    monkeypatch.setattr(config, "TIMING_ENABLED", False)
    monkeypatch.setattr(config, "TIMING_LOG", tmp_path / "logs" / "timings.jsonl")
    monkeypatch.setattr(config, "NOTIFY_CHANNEL", "none")
    monkeypatch.setattr(config, "NOTIFY_WEBHOOK_URL", "")
    monkeypatch.setattr(config, "NOTIFY_TELEGRAM_TOKEN", "")
    monkeypatch.setattr(config, "NOTIFY_TELEGRAM_CHAT_ID", "")
    monkeypatch.setattr(config, "WEB_PORT", 0)          # never probe the live web port in tests
    # Keep pagination pacing off in unit tests; export is tested explicitly.
    monkeypatch.setattr(config, "RATES_MIN_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(config, "RATES_EXPORT_ENABLED", False)
    # Tests must never spawn a real Windows tray process.
    monkeypatch.setenv("DUMME_NO_TRAY", "1")
    # The worker tests exercise due assignment logic; let them behave as if a UI is alive.
    # test_session_lock tests the real function through its direct import.
    monkeypatch.setattr("session_lock.is_held", lambda _path: True)
