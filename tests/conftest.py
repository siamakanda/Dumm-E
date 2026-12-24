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
# CI has no .env: give the mocked-portal CLI tests non-empty portal credentials. Tests that
# exercise the missing-credentials setup flow monkeypatch these to empty explicitly.
config.USERNAME = "test-portal-user"
config.PASSWORD = "test-portal-password"

# Tests compute fixture password hashes at import time, so lower the scrypt cost before any
# test module imports webapp.security. Production keeps the full cost from security.py.
from webapp import security as _security  # noqa: E402

_security.SCRYPT_N = 2 ** 4
_security.SCRYPT_R = 1
_security.SCRYPT_P = 1


# Temp paths created/repointed for every test so nothing touches the real data/ directory.
_TEMP_PATHS = {
    "DECK_RESPONSES": "deck_responses.jsonl",
    "INBOX_DIR": "inbox",
    "CONVERTED_DIR": "inbox/converted",
    "PROCESSED_DIR": "inbox/processed",
    "ASSIGNMENTS_DB": "dumm_e.db",
    "ASSIGNMENTS_AUDIT": "assignments.jsonl",
    "OPERATIONS_LOG": "operations.jsonl",
    "EXPORTS_DIR": "exports",
    "ARCHIVE_DIR": "archive",
    "STATE_FILE": "state.json",
    "WORKER_LOCK": "worker.lock",
    "ENV_FILE": ".env",
    "BACKUP_DIR": "backups",
    "WORKER_LOG": "logs/worker.jsonl",
    "WEB_LOG": "logs/web.jsonl",
    "ADMIN_AUDIT": "admin_audit.jsonl",
    "DIFF_CACHE_DIR": "diff_cache",
    "TIMING_LOG": "logs/timings.jsonl",
}
_CREATED_DIRS = ("INBOX_DIR", "CONVERTED_DIR", "PROCESSED_DIR")

# Offline, fast, harmless defaults: no live portal health checks, notifications or telemetry.
_FIXED_SETTINGS = {
    "WEB_LOG_MAX_BYTES": 5242880,
    "WEB_LOG_ROTATIONS": 3,
    "ADMIN_AUDIT_MAX_BYTES": 5242880,
    "ADMIN_AUDIT_ROTATIONS": 3,
    "TIMING_ENABLED": False,
    "NOTIFY_CHANNEL": "none",
    "NOTIFY_WEBHOOK_URL": "",
    "NOTIFY_TELEGRAM_TOKEN": "",
    "NOTIFY_TELEGRAM_CHAT_ID": "",
    "NOTIFY_SMTP_HOST": "",
    "NOTIFY_SMTP_PORT": 587,
    "NOTIFY_SMTP_SECURITY": "starttls",
    "NOTIFY_SMTP_USER": "",
    "NOTIFY_SMTP_PASSWORD": "",
    "NOTIFY_EMAIL_FROM": "",
    "NOTIFY_EMAIL_TO": "",
    "NOTIFY_EMAIL_SUBJECT_PREFIX": "[Dumm-E]",
    "NOTIFY_MAX_ATTEMPTS": 6,
    "NOTIFY_RETRY_BASE_SECONDS": 60,
    "NOTIFY_RETRY_MAX_SECONDS": 3600,
    "NOTIFY_FLUSH_LIMIT": 10,
    "NOTIFY_STALE_SENDING_SECONDS": 300,
    "NOTIFY_DISPATCH_INTERVAL_SECONDS": 15,
    "NOTIFY_RETENTION_DAYS": 30,
    "HEALTHCHECK_PING_URL": "",
    "HEALTHCHECK_INTERVAL_SECONDS": 60,
    "HEALTHCHECK_TIMEOUT_SECONDS": 5,
    "WEB_PORT": 0,          # never probe the live web port in tests
    "RATES_MIN_INTERVAL_SECONDS": 0.0,
    "RATES_EXPORT_ENABLED": False,   # export is tested explicitly
    "PORTAL_HEALTH_ENABLED": False,  # health tests opt in explicitly
    "PORTAL_HEALTH_INTERVAL_SECONDS": 600,
    "PORTAL_HEALTH_FAILURE_THRESHOLD": 2,
    "PORTAL_HEALTH_REMINDER_SECONDS": 3600,
    "PORTAL_HEALTH_URGENT_HOURS": 4,
    "PORTAL_HEALTH_TRUNK_NAME": "BTCL TNT TRUNK",
    "PORTAL_HEALTH_PAUSE_ON_BROKEN": True,
    "PORTAL_HEALTH_OPERATION_TTL_SECONDS": 3600,
    "PORTAL_PRECHECK_MINUTES": (30, 10),
}


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    # Active-deck row cache is process-global; never carry it between tests.
    diff_runner.clear_cache()
    # Console/TTY tests assert escape output; a NO_COLOR/DUMME_PLAIN inherited from the shell
    # must not silently disable it for the whole suite.
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("DUMME_PLAIN", raising=False)
    for name, relative in _TEMP_PATHS.items():
        target = tmp_path / relative
        if name in _CREATED_DIRS:
            target.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(config, name, target)
    for name, value in _FIXED_SETTINGS.items():
        monkeypatch.setattr(config, name, value)
