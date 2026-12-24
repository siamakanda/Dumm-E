"""Configuration for Dumm-E CLI: portal credentials, paths and conversion defaults.

Everything is overridable from ``.env``; secrets are never hardcoded.
"""
import json
import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).parent
ENV_FILE = ROOT / ".env"
load_dotenv(ENV_FILE)

_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off"})


def env_int(name: str, default: int) -> int:
    """Integer env var with a named, actionable error instead of an opaque ValueError."""
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        return int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer (got {raw!r})") from exc


def env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        return float(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{name} must be a number (got {raw!r})") from exc


def env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    value = raw.strip().lower()
    if value in _TRUE_VALUES:
        return True
    if value in _FALSE_VALUES:
        return False
    raise ValueError(f"{name} must be a boolean (1/0, true/false, yes/no, on/off; got {raw!r})")


def env_path(name: str, default: str | Path) -> Path:
    raw = os.getenv(name)
    return Path(raw) if raw is not None else Path(default)


# ---- switch portal -------------------------------------------------------
BASE_URL = os.getenv("PORTAL_BASE_URL", "https://switchportal.instacall.digital").rstrip("/")
USERNAME = os.getenv("PORTAL_USERNAME", "")
PASSWORD = os.getenv("PORTAL_PASSWORD", "")

# The portal throttles repeated sign-ins; retry a 429 login with a short bounded backoff
# (the worker also reuses its session across ticks so it does not sign in per tick).
PORTAL_LOGIN_ATTEMPTS = env_int("PORTAL_LOGIN_ATTEMPTS", 3)
PORTAL_LOGIN_BACKOFF_SECONDS = env_float("PORTAL_LOGIN_BACKOFF_SECONDS", 2)
PORTAL_LOGIN_MAX_WAIT_SECONDS = env_float("PORTAL_LOGIN_MAX_WAIT_SECONDS", 10)
# 429 throttling on other retry-safe portal calls (GET/PATCH/DELETE etc; up to RETRY_ATTEMPTS).
PORTAL_THROTTLE_BACKOFF_SECONDS = env_float("PORTAL_THROTTLE_BACKOFF_SECONDS", 2)
PORTAL_THROTTLE_MAX_WAIT_SECONDS = env_float("PORTAL_THROTTLE_MAX_WAIT_SECONDS", 10)

# ---- conversion defaults (AGENTS.md section 3) ---------------------------
# ISO is what the switch's template CSV and upload form use.
EFFECTIVE_DATE_FORMAT = os.getenv("EFFECTIVE_DATE_FORMAT", "%Y-%m-%d")
# Deck names use the human-facing MM/DD/YYYY format.
DECK_NAME_DATE_FORMAT = os.getenv("DECK_NAME_DATE_FORMAT", "%m/%d/%Y")
DEFAULT_INIT_DURATION = 12
DEFAULT_INCREMENT = 6
DEFAULT_BILLING_CYCLE = f"{DEFAULT_INIT_DURATION}/{DEFAULT_INCREMENT}"
BILLING_CYCLE_PRESETS = ("12/6", "6/6")

# Prefixes shorter than NANPA are bare NPANXX codes; they get the country code prepended.
COUNTRY_CODE = "1"
NPXX_LENGTH = 6

# ---- paths ---------------------------------------------------------------
DATA_DIR = ROOT / "data"
# Drop folder: put rate decks here, then just run Dumm-E CLI; it scans this automatically.
INBOX_DIR = env_path("INBOX_DIR", ROOT / "inbox")
# Converted / merged decks land next to the originals, in inbox/converted/.
CONVERTED_DIR = INBOX_DIR / "converted"
# Successfully uploaded originals move here so a re-run does not re-ingest them.
PROCESSED_DIR = INBOX_DIR / "processed"
def ensure_directories() -> None:
    """Create the default local data/inbox directories.

    Called by the CLI, web app and worker entrypoints instead of at import time, so importing
    configuration for a one-off command or test does not touch the filesystem.
    """
    for directory in (DATA_DIR, INBOX_DIR, CONVERTED_DIR, PROCESSED_DIR):
        Path(directory).mkdir(parents=True, exist_ok=True)



# Raw responses from deck creation, kept for further processing.
DECK_RESPONSES = DATA_DIR / "deck_responses.jsonl"
# Dashboard uploads are archived here as <yyyy>/<mm>/<sha-prefix>_<safe-name>.
ARCHIVE_DIR = env_path("ARCHIVE_DIR", DATA_DIR / "archive")
# CSV run-log exports (assignments + deck responses) written on request from the panel.
EXPORTS_DIR = env_path("EXPORTS_DIR", DATA_DIR / "exports")
# Last-used choices (trunk etc.) so the UI can pre-select them.
STATE_FILE = env_path("STATE_FILE", DATA_DIR / "state.json")
# Held by the continuous dashboard worker (--worker) so two workers cannot run at once.
WORKER_LOCK = DATA_DIR / "worker.lock"

# ---- rate diff against the trunk's live deck (PROJECT_PLAN I4) -----------
# A new deck below this fraction of the active deck's prefixes is probably a Delta being
# uploaded as a Full deck, which would drop every prefix it omits.
PREFIX_COUNT_FULL_WARN = env_float("PREFIX_COUNT_FULL_WARN", 0.70)
# Hard ceiling on how many active-deck rows the diff will download before giving up.
DIFF_MAX_ROWS = env_int("DIFF_MAX_ROWS", 1000000)
# Cache active-deck rows on disk (data/diff_cache) and in memory so repeated diffs and worker
# restarts do not refetch a huge deck; entries are validated against the deck's rate_count.
DIFF_CACHE_DIR = env_path("DIFF_CACHE_DIR", DATA_DIR / "diff_cache")
DIFF_CACHE_SECONDS = env_int("DIFF_CACHE_SECONDS", 86400)
# Once a task is active or rolled back, its per-prefix diff rows are no longer needed for a
# decision. Keep the summary permanently and drop the large detail table after this many days.
DIFF_DETAIL_RETENTION_DAYS = env_int("DIFF_DETAIL_RETENTION_DAYS", 3)
# A transiently unavailable diff (e.g. 429) is retried automatically after this delay, up to
# this many total attempts; re-queueing the job resets the attempt count.
DIFF_RETRY_SECONDS = env_int("DIFF_RETRY_SECONDS", 60)
DIFF_RETRY_ATTEMPTS = env_int("DIFF_RETRY_ATTEMPTS", 3)
# Minimum spacing between rate-deck row page requests (the rates endpoint allows 120/min;
# 0.55s spacing = ~109/min, safely under the cap even for a 234k-row active deck).
RATES_MIN_INTERVAL_SECONDS = env_float("RATES_MIN_INTERVAL_SECONDS", 0.55)
# Prefer the switch's async CSV export (1 POST + poll + 1 file GET) over paging rates rows;
# falls back to paced pagination if export is unavailable.
RATES_EXPORT_ENABLED = env_bool("RATES_EXPORT_ENABLED", True)
RATES_EXPORT_POLL_SECONDS = env_float("RATES_EXPORT_POLL_SECONDS", 0.5)
RATES_EXPORT_TIMEOUT_SECONDS = env_int("RATES_EXPORT_TIMEOUT_SECONDS", 180)
# A per-minute rate above this is almost certainly a typo or a wrong file (PROJECT_PLAN 4.4).
MAX_RATE_WARN = env_float("MAX_RATE_WARN", 0.50)

# ---- dashboard web shell + continuous worker (DASHBOARD_PLAN D0) ---------
# Single-operator login: username + scrypt hash (generate with --hash-password).
WEB_USERNAME = os.getenv("WEB_USERNAME", "")
WEB_PASSWORD_HASH = os.getenv("WEB_PASSWORD_HASH", "")
WEB_SECRET_KEY = os.getenv("WEB_SECRET_KEY", "")
WEB_COOKIE_SECURE = env_bool("WEB_COOKIE_SECURE", True)
WEB_HOST = os.getenv("WEB_HOST", "127.0.0.1")
WEB_PORT = env_int("WEB_PORT", 8000)
MAX_UPLOAD_MB = env_int("MAX_UPLOAD_MB", 50)
# Continuous worker tick + the heartbeat thresholds the dashboard reads.
WORKER_TICK_SECONDS = env_int("WORKER_TICK_SECONDS", 15)
HEARTBEAT_OK_SECONDS = env_int("HEARTBEAT_OK_SECONDS", 120)
HEARTBEAT_WARN_SECONDS = env_int("HEARTBEAT_WARN_SECONDS", 300)

# External heartbeat monitor (optional): the worker pings this URL every interval. Use a
# Healthchecks.io-style check URL; the external service alerts when pings stop. Leave empty
# to disable. Point an external uptime monitor at /healthz as well if desired.
HEALTHCHECK_PING_URL = os.getenv("HEALTHCHECK_PING_URL", "").strip()
HEALTHCHECK_INTERVAL_SECONDS = env_int("HEALTHCHECK_INTERVAL_SECONDS", 60)
HEALTHCHECK_TIMEOUT_SECONDS = env_int("HEALTHCHECK_TIMEOUT_SECONDS", 5)

# ---- portal API contract health (canary + fail-safe gate) ----------------
PORTAL_HEALTH_ENABLED = env_bool("PORTAL_HEALTH_ENABLED", True)
# How often the worker runs the read-only contract canary (seconds).
PORTAL_HEALTH_INTERVAL_SECONDS = env_int("PORTAL_HEALTH_INTERVAL_SECONDS", 600)
# Transient failures (timeout/5xx/429) need this many consecutive probes before "broken".
PORTAL_HEALTH_FAILURE_THRESHOLD = env_int("PORTAL_HEALTH_FAILURE_THRESHOLD", 2)
# Repeat a still-broken alert on this cadence (seconds).
PORTAL_HEALTH_REMINDER_SECONDS = env_int("PORTAL_HEALTH_REMINDER_SECONDS", 3600)
# Pending activations due within this many hours trigger the louder urgent alert.
PORTAL_HEALTH_URGENT_HOURS = env_int("PORTAL_HEALTH_URGENT_HOURS", 4)
# Trunk used by the canary (empty means the first trunk the portal returns).
PORTAL_HEALTH_TRUNK_NAME = os.getenv("PORTAL_HEALTH_TRUNK_NAME", "BTCL TNT TRUNK").strip()
# Skip mutating worker operations while the contract is definitively broken.
PORTAL_HEALTH_PAUSE_ON_BROKEN = os.getenv(
    "PORTAL_HEALTH_PAUSE_ON_BROKEN", "1").strip().lower() not in ("0", "false", "no", "off")
# Live-operation failures (import/export/assign) expire after this long without repetition;
# a successful operation on the same endpoint clears them sooner.
PORTAL_HEALTH_OPERATION_TTL_SECONDS = env_int("PORTAL_HEALTH_OPERATION_TTL_SECONDS", 3600)


def _precheck_minutes(raw: str) -> tuple[int, ...]:
    values: set[int] = set()
    for part in str(raw or "").split(","):
        try:
            minutes = int(part.strip())
        except ValueError:
            continue
        if minutes > 0:
            values.add(minutes)
    return tuple(sorted(values, reverse=True))


# Pre-activation canary windows (minutes before a scheduled activation).
# Set to "0" or leave empty to disable pre-activation probes.
PORTAL_PRECHECK_MINUTES = _precheck_minutes(os.getenv("PORTAL_PRECHECK_MINUTES", "30,10"))

# ---- create-deck intent log (PROJECT_PLAN I5) ----------------------------
# Written before and after a deck create, so a process crash cannot lead to a duplicate deck.
OPERATIONS_LOG = env_path("OPERATIONS_LOG", DATA_DIR / "operations.jsonl")

# ---- scheduled assignment (step 7) --------------------------------------
# Pending assignments and their status live in SQLite; raw responses go to JSONL.
ASSIGNMENTS_DB = env_path("ASSIGNMENTS_DB", DATA_DIR / "dumm_e.db")
ASSIGNMENTS_AUDIT = DATA_DIR / "assignments.jsonl"
# Assignments fire at this hour UTC when no explicit time is chosen.
ASSIGN_HOUR_UTC = 0
ASSIGN_MAX_ATTEMPTS = 3
# A crashed worker's "running" job is reclaimed after this long.
ASSIGN_STALE_MINUTES = env_int("ASSIGN_STALE_MINUTES", 30)
# Failed jobs retry after 1x, 2x ... this many minutes.
ASSIGN_RETRY_BASE_MINUTES = env_int("ASSIGN_RETRY_BASE_MINUTES", 60)

# ---- missed schedules (DASHBOARD_PLAN §8.5) ------------------------------
# A pending assignment missed by more than this many hours is marked failed instead of
# silently firing very late; the operator is expected to review and reschedule.
ASSIGN_MAX_LATENESS_HOURS = env_int("ASSIGN_MAX_LATENESS_HOURS", 24)
# If a pending assignment is still not active this many seconds after its scheduled time, send
# one overdue email (rescheduling creates a new schedule/notification).
ASSIGN_OVERDUE_GRACE_SECONDS = env_int("ASSIGN_OVERDUE_GRACE_SECONDS", 300)

# ---- SQLite backups (M10 / D8) -------------------------------------------
BACKUP_DIR = env_path("BACKUP_DIR", DATA_DIR / "backups")
BACKUP_KEEP = env_int("BACKUP_KEEP", 3)
PRE_RESTORE_KEEP = env_int("PRE_RESTORE_KEEP", 5)
# Archive cleanup only deletes unreferenced files older than this (job_files references are kept).
ARCHIVE_RETENTION_DAYS = env_int("ARCHIVE_RETENTION_DAYS", 180)
# Finished (active/rolled-back) tasks keep their archived originals/converted files for review
# for this many days after activation/rollback; then the files are removed and the task metadata
# stays. 0 disables this automatic cleanup.
ARCHIVE_FILE_RETENTION_DAYS = env_int("ARCHIVE_FILE_RETENTION_DAYS", 14)
# Archived (terminal) tasks older than this can be removed with --cleanup-archived-tasks --yes.
# 0 disables the cleanup. The switch deck and its ownership ledger are never touched.
ARCHIVED_TASK_RETENTION_DAYS = env_int("ARCHIVED_TASK_RETENTION_DAYS", 30)
# Deck retention (--prune-decks): keep the currently assigned deck + newest N Dumm-E decks/trunk.
DECK_KEEP_PER_TRUNK = env_int("DECK_KEEP_PER_TRUNK", 4)

# ---- notifications (M10 / D8) --------------------------------------------
# none|slack|discord|webhook|telegram|email - failures, rollbacks and portal API alerts.
NOTIFY_CHANNEL = os.getenv("NOTIFY_CHANNEL", "none").strip().lower() or "none"
NOTIFY_WEBHOOK_URL = os.getenv("NOTIFY_WEBHOOK_URL", "").strip()
NOTIFY_TELEGRAM_TOKEN = os.getenv("NOTIFY_TELEGRAM_TOKEN", "").strip()
NOTIFY_TELEGRAM_CHAT_ID = os.getenv("NOTIFY_TELEGRAM_CHAT_ID", "").strip()
NOTIFY_TIMEOUT_SECONDS = env_int("NOTIFY_TIMEOUT_SECONDS", 10)
# SMTP email channel (NOTIFY_CHANNEL=email). stdlib smtplib; no extra dependency.
NOTIFY_SMTP_HOST = os.getenv("NOTIFY_SMTP_HOST", "").strip()
NOTIFY_SMTP_PORT = env_int("NOTIFY_SMTP_PORT", 587)
# starttls (587) | ssl (465) | none (plain relay)
NOTIFY_SMTP_SECURITY = os.getenv("NOTIFY_SMTP_SECURITY", "starttls").strip().lower()
NOTIFY_SMTP_USER = os.getenv("NOTIFY_SMTP_USER", "").strip()
NOTIFY_SMTP_PASSWORD = os.getenv("NOTIFY_SMTP_PASSWORD", "")
# From address defaults to NOTIFY_SMTP_USER; To is a comma-separated recipient list.
NOTIFY_EMAIL_FROM = os.getenv("NOTIFY_EMAIL_FROM", "").strip()
NOTIFY_EMAIL_TO = os.getenv("NOTIFY_EMAIL_TO", "").strip()
NOTIFY_EMAIL_SUBJECT_PREFIX = os.getenv("NOTIFY_EMAIL_SUBJECT_PREFIX", "[Dumm-E]").strip() or "[Dumm-E]"
# Durable notification outbox: retry transient failures with exponential backoff.
NOTIFY_MAX_ATTEMPTS = env_int("NOTIFY_MAX_ATTEMPTS", 6)
NOTIFY_RETRY_BASE_SECONDS = env_int("NOTIFY_RETRY_BASE_SECONDS", 60)
NOTIFY_RETRY_MAX_SECONDS = env_int("NOTIFY_RETRY_MAX_SECONDS", 3600)
NOTIFY_FLUSH_LIMIT = env_int("NOTIFY_FLUSH_LIMIT", 10)
# A row stuck in 'sending' (crashed process) is reclaimed back to pending after this long.
NOTIFY_STALE_SENDING_SECONDS = env_int("NOTIFY_STALE_SENDING_SECONDS", 300)
NOTIFY_DISPATCH_INTERVAL_SECONDS = env_int("NOTIFY_DISPATCH_INTERVAL_SECONDS", 15)
# Sent/failed outbox rows older than this many days are pruned (0 disables).
NOTIFY_RETENTION_DAYS = env_int("NOTIFY_RETENTION_DAYS", 30)

# ---- structured worker logs (M10 / D8) ------------------------------------
# JSONL records (one object per line) with job_id where relevant; shown on /system.
WORKER_LOG = env_path("WORKER_LOG", ROOT / "logs" / "worker.jsonl")
# Rotate worker.jsonl to worker.jsonl.1 once it reaches this size (0 disables rotation).
WORKER_LOG_MAX_BYTES = env_int("WORKER_LOG_MAX_BYTES", 5242880)
# Structured web/security events (logins, CSRF rejections, mutations, request errors).
WEB_LOG = env_path("WEB_LOG", ROOT / "logs" / "web.jsonl")
WEB_LOG_MAX_BYTES = env_int("WEB_LOG_MAX_BYTES", 5242880)
WEB_LOG_ROTATIONS = env_int("WEB_LOG_ROTATIONS", 3)
# Append-only administrative audit (task deletions, learning changes); survives row deletion.
ADMIN_AUDIT = env_path("ADMIN_AUDIT", DATA_DIR / "admin_audit.jsonl")
# Rotate admin_audit.jsonl to admin_audit.jsonl.1 once it reaches this size (0 disables).
ADMIN_AUDIT_MAX_BYTES = env_int("ADMIN_AUDIT_MAX_BYTES", 5242880)
ADMIN_AUDIT_ROTATIONS = env_int("ADMIN_AUDIT_ROTATIONS", 3)

# ---- timing telemetry (performance profiling) ----------------------------
TIMING_ENABLED = env_bool("TIMING_ENABLED", True)
TIMING_LOG = env_path("TIMING_LOG", ROOT / "logs" / "timings.jsonl")
TIMING_LOG_MAX_BYTES = env_int("TIMING_LOG_MAX_BYTES", 5242880)

# The worker runs continuously under the systemd unit and ticks on WORKER_TICK_SECONDS. The
# one storage contract for queue timestamps is ISO-8601 UTC, second precision, trailing Z.
# assignments.py writes it, dates.py converts into it, and the SQLite UNIQUE(deck_id,
# trunk_id, run_at) constraint plus the due-index all depend on this exact shape.
UTC_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def append_jsonl(path: str | Path, record: dict) -> None:
    """Append one JSON record as a single UTF-8 line, creating parent directories if needed."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    try:
        # Audit/log files can contain job metadata and error details; keep them owner-only.
        os.chmod(target, 0o600)
    except OSError:
        pass


def require_credentials() -> None:
    if not str(USERNAME).strip() or not str(PASSWORD).strip():
        raise RuntimeError("Set PORTAL_USERNAME and PORTAL_PASSWORD in .env")


