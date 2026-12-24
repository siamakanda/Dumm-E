"""Failure, rollback and portal-health notifications (M10 / D8).

Channels: Slack, Discord, generic webhook, Telegram, or SMTP email. Every notification is
recorded in the SQLite ``notifications`` outbox before delivery; an immediate attempt is made,
and transient failures retry with exponential backoff in the worker. Sending is best-effort:
it never raises and never blocks a job. Secrets are redacted from errors, subjects and bodies.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import smtplib
import sqlite3
import ssl
from email.message import EmailMessage
from email.utils import formataddr, getaddresses, parseaddr

import requests

import config
import db

_SECRET_ATTRS = ("PASSWORD", "WEB_PASSWORD_HASH", "WEB_SECRET_KEY",
                 "NOTIFY_WEBHOOK_URL", "NOTIFY_TELEGRAM_TOKEN", "NOTIFY_SMTP_PASSWORD")


class NotificationConfigError(ValueError):
    """Permanent notification configuration problem (do not retry)."""


def _redact(text) -> str:
    cleaned = str(text or "")
    for attr in _SECRET_ATTRS:
        secret = str(getattr(config, attr, "") or "")
        if len(secret) >= 4 and secret in cleaned:
            cleaned = cleaned.replace(secret, "***")
    return cleaned


def _redact_value(value):
    """Recursively redact configured secrets from JSON-like detail values."""
    if isinstance(value, str):
        return _redact(value)
    if isinstance(value, dict):
        return {key: _redact_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact_value(item) for item in value]
    return value


def _channel_name() -> str:
    return str(config.NOTIFY_CHANNEL or "none").strip().lower() or "none"


def enabled() -> bool:
    return _channel_name() not in ("", "none", "off")


def _parse(stamp: str) -> dt.datetime:
    return dt.datetime.strptime(str(stamp), config.UTC_FORMAT).replace(
        tzinfo=dt.timezone.utc)


def _add_seconds(stamp: str, seconds: int) -> str:
    moment = _parse(stamp) + dt.timedelta(seconds=int(seconds))
    return moment.strftime(config.UTC_FORMAT)


def _dispatch(channel: str, *, event: str, text: str, level: str,
              job_id: int | None, details: dict | None) -> dict:
    """Deliver one notification over the chosen channel; raises on failure."""
    if channel in ("webhook", "slack", "discord"):
        url = str(config.NOTIFY_WEBHOOK_URL or "").strip()
        if not url:
            raise NotificationConfigError("NOTIFY_WEBHOOK_URL is not set")
        if channel == "slack":
            payload = {"text": text}
        elif channel == "discord":
            payload = {"content": text}
        else:
            payload = {"text": text, "event": event, "level": level,
                       "job_id": job_id, "details": details or {}}
        response = requests.post(url, json=payload,
                                 timeout=config.NOTIFY_TIMEOUT_SECONDS)
        response.raise_for_status()
        return {"sent": True, "channel": channel, "status_code": response.status_code}
    if channel == "telegram":
        token = str(config.NOTIFY_TELEGRAM_TOKEN or "").strip()
        chat_id = str(config.NOTIFY_TELEGRAM_CHAT_ID or "").strip()
        if not token or not chat_id:
            raise NotificationConfigError(
                "NOTIFY_TELEGRAM_TOKEN and NOTIFY_TELEGRAM_CHAT_ID are required")
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        response = requests.post(url, json={"chat_id": chat_id, "text": text},
                                 timeout=config.NOTIFY_TIMEOUT_SECONDS)
        response.raise_for_status()
        return {"sent": True, "channel": channel, "status_code": response.status_code}
    if channel in ("email", "smtp"):
        return _send_email(event=event, text=text, level=level, job_id=job_id,
                           details=details)
    raise NotificationConfigError(f"unknown NOTIFY_CHANNEL '{channel}'")


def _email_recipients(raw) -> list[str]:
    cleaned = str(raw or "").replace("\r", " ").replace("\n", " ").replace(";", ",")
    recipients: list[str] = []
    for name, address in getaddresses([cleaned]):
        if not address:
            continue
        if "@" not in address:
            raise NotificationConfigError(
                "NOTIFY_EMAIL_TO contains an invalid recipient address")
        recipients.append(formataddr((name, address)) if name else address)
    if not recipients:
        raise NotificationConfigError("NOTIFY_EMAIL_TO is not set")
    return recipients


def _email_sender(raw_from, smtp_user: str) -> str:
    candidate = str(raw_from or "").strip() or str(smtp_user or "").strip()
    if not candidate:
        raise NotificationConfigError("NOTIFY_EMAIL_FROM or NOTIFY_SMTP_USER is required")
    name, address = parseaddr(candidate.replace("\r", " ").replace("\n", " "))
    if not address or "@" not in address:
        raise NotificationConfigError("NOTIFY_EMAIL_FROM is not a valid email address")
    return formataddr((name, address)) if name else address


_EVENT_LABELS = {
    "deck_activated": "Rate deck activated",
    "job_failed": "Job failed",
    "job_rejected": "Job rejected",
    "job_needs_input": "Job needs input",
    "job_activation_blocked": "Activation blocked",
    "portal_api_broken": "Portal API broken",
    "portal_api_urgent": "Portal API broken (urgent)",
    "portal_api_recovered": "Portal API recovered",
    "assignment_failed": "Assignment failed",
    "assignment_missed": "Assignment missed",
    "scheduled_activation_overdue": "Scheduled activation overdue",
    "rollback_failed": "Rollback failed",
    "backup_failed": "Backup failed",
    "task_discard_failed": "Task discard failed",
    "worker_error": "Worker error",
    "test_email": "Test email",
}
_DETAIL_LABELS = {
    "deck_name": "Deck",
    "deck_id": "Deck ID",
    "trunk_name": "Trunk",
    "trunk_id": "Trunk ID",
    "previous_deck_id": "Previous deck",
    "activated_at": "Activated at",
    "already_assigned": "Already assigned",
    "reload_pushed": "Reload pushed",
    "dashboard_job_id": "Task ID",
    "assignment_id": "Assignment ID",
    "job_id": "Job ID",
    "reason": "Reason",
    "error": "Error",
    "file": "File",
    "rows": "Rows",
    "run_at": "Scheduled time",
    "planned_run_at": "Planned activation",
    "previous_error": "Previous error",
    "lateness_hours": "Hours late",
    "next_attempt_at": "Next attempt",
    "status": "Status",
}
_DETAIL_ORDER = (
    "deck_name", "deck_id", "trunk_name", "trunk_id", "previous_deck_id",
    "activated_at", "reload_pushed", "already_assigned", "run_at",
    "planned_run_at", "dashboard_job_id", "assignment_id", "job_id",
    "reason", "error", "previous_error", "file", "rows", "lateness_hours",
)


def _human_event(event) -> str:
    raw = str(event or "notification").strip()
    if raw in _EVENT_LABELS:
        return _EVENT_LABELS[raw]
    text = raw.replace("_", " ").replace("-", " ").strip()
    return text[:1].upper() + text[1:] if text else "Notification"


def _human_scalar(value) -> str:
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if value is None or value == "":
        return "—"
    return " ".join(str(value).split())


def _human_detail_value(key: str, value) -> str:
    if isinstance(value, str) and key.endswith(("_at", "_run_at")):
        try:
            moment = dt.datetime.strptime(value, config.UTC_FORMAT)
            return moment.strftime("%d %b %Y · %H:%M UTC")
        except (TypeError, ValueError):
            pass
    if key in ("deck_id", "previous_deck_id", "dashboard_job_id", "job_id",
               "assignment_id") and isinstance(value, int) and not isinstance(value, bool):
        return f"#{value}"
    return _human_scalar(value)


def _detail_lines(details: dict, *, indent: int = 0) -> list[str]:
    """Render notification details as aligned, human-readable plain-text lines."""
    if not isinstance(details, dict):
        return [f"{'  ' * indent}{_human_scalar(details)}"]
    keys = [key for key in _DETAIL_ORDER if key in details]
    keys += [key for key in details if key not in _DETAIL_ORDER]
    label_width = max((len(_DETAIL_LABELS.get(key, str(key).replace("_", " ").capitalize()))
                       for key in keys), default=0) + 2
    lines: list[str] = []
    pad = "  " * indent
    for key in keys:
        value = details[key]
        label = _DETAIL_LABELS.get(key, str(key).replace("_", " ").capitalize())
        if isinstance(value, dict):
            lines.append(f"{pad}{label}:")
            lines.extend(_detail_lines(value, indent=indent + 1))
        elif isinstance(value, (list, tuple)):
            if not value:
                lines.append(f"{pad}{label}: —")
            elif all(not isinstance(item, (dict, list, tuple)) for item in value):
                rendered = ", ".join(_human_detail_value(key, item) for item in value)
                lines.append(f"{pad}{(label + ':').ljust(label_width)}{rendered}")
            else:
                lines.append(f"{pad}{label}:")
                for item in value:
                    if isinstance(item, dict):
                        sub = _detail_lines(item, indent=indent + 1)
                        if sub:
                            lines.append(f"{pad}  - {sub[0].strip()}")
                            lines.extend(f"{pad}    {line.strip()}" for line in sub[1:])
                    elif isinstance(item, (list, tuple)):
                        lines.append(f"{pad}  - " + ", ".join(
                            _human_scalar(part) for part in item))
                    else:
                        lines.append(f"{pad}  - {_human_scalar(item)}")
        else:
            lines.append(f"{pad}{(label + ':').ljust(label_width)}{_human_detail_value(key, value)}")
    return lines


EMAIL_RECIPIENTS_MANAGED_KEY = "email_recipients_managed"
EMAIL_FROM_OVERRIDE_KEY = "notify_email_from_override"
EMAIL_SUBJECT_PREFIX_OVERRIDE_KEY = "notify_email_subject_prefix_override"
EMAIL_EVENT_PREFS_KEY = "notify_email_events"
EMAIL_TEST_LAST_KEY = "notify_test_last_at"
MAX_EMAIL_RECIPIENTS = 50
EMAIL_EVENT_CATEGORIES = (
    ("activation", "Deck activated"),
    ("failures", "Failures & rollbacks"),
    ("portal", "Portal API health"),
)
_EMAIL_EVENT_GROUPS = {
    "deck_activated": "activation",
    "job_failed": "failures",
    "job_rejected": "failures",
    "job_needs_input": "failures",
    "job_activation_blocked": "failures",
    "assignment_failed": "failures",
    "assignment_missed": "failures",
    "scheduled_activation_overdue": "failures",
    "rollback_failed": "failures",
    "backup_failed": "failures",
    "task_discard_failed": "failures",
    "task_discard_warning": "failures",
    "worker_error": "failures",
    "rollback": "failures",
    "portal_api_broken": "portal",
    "portal_api_urgent": "portal",
    "portal_api_recovered": "portal",
}
_EMAIL_ADDRESS_RE = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+$")


def _setting_value(conn, key: str) -> str | None:
    try:
        row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return str(row[0]) if row and row[0] is not None else None
    except sqlite3.Error:
        return None


def _setting_set(conn, key: str, value: str | None) -> None:
    if value is None or str(value).strip() == "":
        conn.execute("DELETE FROM settings WHERE key=?", (key,))
        return
    conn.execute(
        "INSERT INTO settings(key, value) VALUES(?, ?)"
        " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, str(value)))


def _open_conn(conn):
    if conn is not None:
        return conn, False
    return db.connect(), True


def _close_conn(active, owned: bool) -> None:
    if owned and active is not None:
        active.close()


def normalize_email_recipient(email, name: str = "") -> tuple[str, str]:
    """Validate and normalize one recipient; return ``(lowercase email, display name)``."""
    raw = str(email or "").replace("\r", " ").replace("\n", " ").strip()
    if not raw:
        raise ValueError("Email address is required.")
    if len(raw) > 254:
        raise ValueError("Email address must be at most 254 characters.")
    if any(character in raw for character in " \t,;<>"):
        raise ValueError("Enter a single email address, e.g. ops@example.com.")
    parsed_name, address = parseaddr(raw)
    if (parsed_name or address != raw or not _EMAIL_ADDRESS_RE.match(address)):
        raise ValueError("Enter a valid email address, e.g. ops@example.com.")
    display = " ".join(str(name or "").replace("\r", " ").replace("\n", " ").split())
    if len(display) > 100:
        raise ValueError("Recipient name must be at most 100 characters.")
    return address.lower(), display


def _env_email_records() -> list[dict]:
    cleaned = str(config.NOTIFY_EMAIL_TO or "").replace("\r", " ").replace(
        "\n", " ").replace(";", ",")
    records: list[dict] = []
    for name, address in getaddresses([cleaned]):
        if not address:
            continue
        records.append({"id": None, "email": address.strip(),
                        "name": " ".join(name.split()), "active": True})
    return records


def email_recipient_records(*, conn=None) -> dict:
    """All configured recipients and whether SQLite management is active."""
    active, owned = _open_conn(conn)
    try:
        managed = str(_setting_value(active, EMAIL_RECIPIENTS_MANAGED_KEY) or "").strip().lower() in (
            "1", "true", "yes", "on")
        if not managed:
            return {"managed": False, "recipients": _env_email_records()}
        rows = active.execute(
            "SELECT id, email, name, active FROM email_recipients ORDER BY id").fetchall()
        return {"managed": True, "recipients": [{
            "id": int(row[0]), "email": str(row[1]),
            "name": str(row[2] or ""), "active": bool(row[3])} for row in rows]}
    except sqlite3.Error:
        return {"managed": False, "recipients": _env_email_records()}
    finally:
        _close_conn(active, owned)


def _formatted_recipient(record: dict) -> str:
    email_value = str(record.get("email") or "").strip()
    name = " ".join(str(record.get("name") or "").replace("\r", " ").replace(
        "\n", " ").split())
    return formataddr((name, email_value)) if name else email_value


def _delivery_recipients(*, conn=None) -> list[str]:
    """Resolve active recipients at delivery time; never silently fall back when managed."""
    data = email_recipient_records(conn=conn)
    if not data["managed"]:
        return _email_recipients(config.NOTIFY_EMAIL_TO)
    active = [item for item in data["recipients"] if item.get("active")]
    if not active:
        raise NotificationConfigError("No active email recipients configured")
    recipients: list[str] = []
    for item in active:
        try:
            normalize_email_recipient(item.get("email"), item.get("name") or "")
        except ValueError as exc:
            raise NotificationConfigError(
                f"Invalid configured email recipient '{item.get('email') or ''}': {exc}") from exc
        recipients.append(_formatted_recipient(item))
    return recipients


def effective_email_from(*, conn=None) -> str:
    active, owned = _open_conn(conn)
    try:
        override = str(_setting_value(active, EMAIL_FROM_OVERRIDE_KEY) or "").strip()
        return override or str(config.NOTIFY_EMAIL_FROM or "")
    finally:
        _close_conn(active, owned)


def effective_email_subject_prefix(*, conn=None) -> str:
    active, owned = _open_conn(conn)
    try:
        override = str(_setting_value(
            active, EMAIL_SUBJECT_PREFIX_OVERRIDE_KEY) or "").strip()
        return (override or str(config.NOTIFY_EMAIL_SUBJECT_PREFIX or "").strip()
                or "[Dumm-E]")
    finally:
        _close_conn(active, owned)


def start_managing_email_recipients(*, conn=None, now: str | None = None) -> int:
    """Import .env recipients into SQLite and make the database list authoritative."""
    active, owned = _open_conn(conn)
    stamp = now or db.now_utc()
    try:
        with active:
            if str(_setting_value(active, EMAIL_RECIPIENTS_MANAGED_KEY) or "").strip().lower() in (
                    "1", "true", "yes", "on"):
                return 0
            records = _env_email_records()
            if len(records) > MAX_EMAIL_RECIPIENTS:
                raise ValueError(
                    f"NOTIFY_EMAIL_TO has more than {MAX_EMAIL_RECIPIENTS} recipients - "
                    "import fewer before managing them here.")
            normalized = []
            for record in records:
                try:
                    email_value, name = normalize_email_recipient(
                        record.get("email"), record.get("name") or "")
                except ValueError as exc:
                    raise ValueError(
                        f"NOTIFY_EMAIL_TO contains an invalid recipient address: "
                        f"{record.get('email') or ''} ({exc})") from exc
                if email_value not in {item[0] for item in normalized}:
                    normalized.append((email_value, name))
            inserted = 0
            for email_value, name in normalized:
                cur = active.execute(
                    "INSERT OR IGNORE INTO email_recipients"
                    " (email, name, active, created_at, updated_at)"
                    " VALUES (?, ?, 1, ?, ?)", (email_value, name or None, stamp, stamp))
                inserted += int(cur.rowcount or 0)
            _setting_set(active, EMAIL_RECIPIENTS_MANAGED_KEY, "1")
            return inserted
    finally:
        _close_conn(active, owned)


def add_email_recipient(email, name: str = "", *, conn=None,
                        now: str | None = None) -> dict:
    email_value, display = normalize_email_recipient(email, name)
    active, owned = _open_conn(conn)
    stamp = now or db.now_utc()
    try:
        if str(_setting_value(active, EMAIL_RECIPIENTS_MANAGED_KEY) or "").strip().lower() not in (
                "1", "true", "yes", "on"):
            raise ValueError("Start managing recipients before adding new ones.")
        with active:
            count = int(active.execute(
                "SELECT COUNT(*) FROM email_recipients").fetchone()[0] or 0)
            if count >= MAX_EMAIL_RECIPIENTS:
                raise ValueError(
                    f"At most {MAX_EMAIL_RECIPIENTS} email recipients can be configured.")
            try:
                cur = active.execute(
                    "INSERT INTO email_recipients"
                    " (email, name, active, created_at, updated_at)"
                    " VALUES (?, ?, 1, ?, ?)", (email_value, display or None, stamp, stamp))
            except sqlite3.IntegrityError as exc:
                raise ValueError(
                    f"Recipient {email_value} is already in the list.") from exc
            return {"id": int(cur.lastrowid), "email": email_value,
                    "name": display, "active": True}
    finally:
        _close_conn(active, owned)


def update_email_recipient(recipient_id: int, email, name: str = "", *,
                           conn=None, now: str | None = None) -> dict:
    email_value, display = normalize_email_recipient(email, name)
    active, owned = _open_conn(conn)
    stamp = now or db.now_utc()
    try:
        with active:
            row = active.execute(
                "SELECT id, active, created_at FROM email_recipients WHERE id=?",
                (int(recipient_id),)).fetchone()
            if row is None:
                raise LookupError(f"email recipient {recipient_id} not found")
            try:
                active.execute(
                    "UPDATE email_recipients SET email=?, name=?, updated_at=? WHERE id=?",
                    (email_value, display or None, stamp, int(recipient_id)))
            except sqlite3.IntegrityError as exc:
                raise ValueError(
                    f"Recipient {email_value} is already in the list.") from exc
            return {"id": int(row[0]), "email": email_value, "name": display,
                    "active": bool(row[1])}
    finally:
        _close_conn(active, owned)


def toggle_email_recipient(recipient_id: int, *, conn=None,
                           now: str | None = None) -> dict:
    active, owned = _open_conn(conn)
    stamp = now or db.now_utc()
    try:
        with active:
            row = active.execute(
                "SELECT id, email, name, active FROM email_recipients WHERE id=?",
                (int(recipient_id),)).fetchone()
            if row is None:
                raise LookupError(f"email recipient {recipient_id} not found")
            new_active = 0 if bool(row[3]) else 1
            active.execute(
                "UPDATE email_recipients SET active=?, updated_at=? WHERE id=?",
                (new_active, stamp, int(recipient_id)))
            return {"id": int(row[0]), "email": str(row[1]), "name": str(row[2] or ""),
                    "active": bool(new_active)}
    finally:
        _close_conn(active, owned)


def delete_email_recipient(recipient_id: int, *, conn=None) -> dict:
    active, owned = _open_conn(conn)
    try:
        with active:
            row = active.execute(
                "SELECT id, email, name, active FROM email_recipients WHERE id=?",
                (int(recipient_id),)).fetchone()
            if row is None:
                raise LookupError(f"email recipient {recipient_id} not found")
            active.execute("DELETE FROM email_recipients WHERE id=?", (int(recipient_id),))
            return {"id": int(row[0]), "email": str(row[1]), "name": str(row[2] or ""),
                    "active": bool(row[3])}
    finally:
        _close_conn(active, owned)


def save_email_options(*, email_from: str = "", subject_prefix: str = "",
                       conn=None) -> dict:
    from_value = " ".join(str(email_from or "").replace("\r", " ").replace(
        "\n", " ").split())
    if from_value:
        parsed = getaddresses([from_value])
        if len(parsed) != 1:
            raise ValueError(
                "From address must be a single address, e.g. Dumm-E <alerts@example.com>.")
        parsed_name, address = parsed[0]
        display_name = " ".join(str(parsed_name or "").split())
        if (not address or address != parsed[0][1] or len(address) > 254
                or not _EMAIL_ADDRESS_RE.match(address)
                or any(ch in address for ch in " ,;<>")):
            raise ValueError(
                "From address must be valid, e.g. Dumm-E <alerts@example.com>.")
        if len(display_name) > 100:
            raise ValueError("From display name must be at most 100 characters.")
        from_value = formataddr((display_name, address)) if display_name else address
    prefix_value = " ".join(str(subject_prefix or "").replace("\r", " ").replace(
        "\n", " ").split())
    if len(prefix_value) > 40:
        raise ValueError("Subject prefix must be at most 40 characters.")
    active, owned = _open_conn(conn)
    try:
        with active:
            _setting_set(active, EMAIL_FROM_OVERRIDE_KEY, from_value or None)
            _setting_set(active, EMAIL_SUBJECT_PREFIX_OVERRIDE_KEY, prefix_value or None)
            return {"email_from": from_value, "subject_prefix": prefix_value}
    finally:
        _close_conn(active, owned)


def email_event_preferences(*, conn=None) -> dict:
    """Which event groups are delivered to email (defaults: all enabled)."""
    active, owned = _open_conn(conn)
    try:
        raw = _setting_value(active, EMAIL_EVENT_PREFS_KEY)
    finally:
        _close_conn(active, owned)
    stored = {}
    if raw:
        try:
            loaded = json.loads(raw)
            if isinstance(loaded, dict):
                stored = loaded
        except ValueError:
            stored = {}
    return {key: bool(stored.get(key, True)) for key, _label in EMAIL_EVENT_CATEGORIES}


def save_email_event_preferences(enabled: dict, *, conn=None) -> dict:
    prefs = {key: bool(enabled.get(key)) for key, _label in EMAIL_EVENT_CATEGORIES}
    active, owned = _open_conn(conn)
    try:
        with active:
            _setting_set(active, EMAIL_EVENT_PREFS_KEY, json.dumps(prefs, sort_keys=True))
            return prefs
    finally:
        _close_conn(active, owned)


def _email_event_allowed(event: str, *, conn=None) -> bool:
    if str(event) == "test_email":
        return True
    group = _EMAIL_EVENT_GROUPS.get(str(event))
    if group is None:
        return True
    return bool(email_event_preferences(conn=conn).get(group, True))


def email_event_groups() -> list[tuple[str, str]]:
    return list(EMAIL_EVENT_CATEGORIES)


def claim_email_test_slot(cooldown_seconds: int = 2, *, now: str | None = None,
                          conn=None) -> bool:
    """Atomically record a test-email attempt; False while within the cooldown."""
    stamp = now or db.now_utc()
    active, owned = _open_conn(conn)
    try:
        with active:
            current = _setting_value(active, EMAIL_TEST_LAST_KEY)
            if current:
                try:
                    elapsed = (_parse(stamp) - _parse(current)).total_seconds()
                except (TypeError, ValueError):
                    elapsed = None
                if elapsed is not None and elapsed < max(0, int(cooldown_seconds)):
                    return False
            _setting_set(active, EMAIL_TEST_LAST_KEY, stamp)
            return True
    finally:
        _close_conn(active, owned)


def email_settings_summary(*, conn=None) -> dict:
    active, owned = _open_conn(conn)
    try:
        data = email_recipient_records(conn=active)
        from_override = str(_setting_value(active, EMAIL_FROM_OVERRIDE_KEY) or "").strip()
        prefix_override = str(_setting_value(
            active, EMAIL_SUBJECT_PREFIX_OVERRIDE_KEY) or "").strip()
    finally:
        _close_conn(active, owned)
    recipients = data["recipients"]
    channel = _channel_name()
    env_from = str(config.NOTIFY_EMAIL_FROM or "")
    env_prefix = str(config.NOTIFY_EMAIL_SUBJECT_PREFIX or "").strip() or "[Dumm-E]"
    env_recipients = _env_email_records()
    return {
        "channel": channel,
        "email_channel": channel in ("email", "smtp"),
        "managed": bool(data["managed"]),
        "source": "Managed here" if data["managed"] else ".env fallback",
        "recipients": recipients,
        "active_count": sum(1 for item in recipients if item.get("active")),
        "total_count": len(recipients),
        "env_recipient_count": len(env_recipients),
        "smtp_configured": bool(str(config.NOTIFY_SMTP_HOST or "").strip()),
        "smtp_host": str(config.NOTIFY_SMTP_HOST or "").strip(),
        "smtp_port": int(config.NOTIFY_SMTP_PORT),
        "smtp_security": str(config.NOTIFY_SMTP_SECURITY or "starttls"),
        "smtp_user": str(config.NOTIFY_SMTP_USER or "").strip(),
        "from_override": from_override,
        "subject_prefix_override": prefix_override,
        "env_from": env_from,
        "env_subject_prefix": env_prefix,
        "effective_from": from_override or env_from or str(config.NOTIFY_SMTP_USER or ""),
        "effective_subject_prefix": prefix_override or env_prefix,
        "event_preferences": email_event_preferences(conn=conn),
        "event_categories": list(EMAIL_EVENT_CATEGORIES),
    }


def _build_email(*, event: str, text: str, level: str, job_id: int | None,
                 details: dict | None, sender: str, recipients: list[str]) -> EmailMessage:
    prefix = effective_email_subject_prefix()
    redacted_text = _redact(text)
    summary = " ".join(redacted_text.split())
    if summary.startswith(prefix):
        summary = summary[len(prefix):].strip()
    subject = f"{prefix} {str(event or 'notification').replace('_', ' ')}".strip()
    if summary:
        subject = f"{subject}: {summary[:90]}"
    body_message = redacted_text
    if body_message.startswith(prefix):
        body_message = body_message[len(prefix):].strip()
    lines = [body_message, ""]
    lines.append(f"Event:  {_human_event(event)}")
    lines.append(f"Level:  {str(level or 'info').strip().capitalize()}")
    if job_id is not None:
        lines.append(f"Task:   #{job_id}")
    if details:
        lines += ["", "Details", "-------"]
        lines.extend(_detail_lines(_redact_value(details)))
    body = _redact("\n".join(lines) + "\n")
    mail = EmailMessage()
    mail["Subject"] = " ".join(subject.split())
    mail["From"] = sender
    mail["To"] = ", ".join(recipients)
    mail.set_content(body)
    return mail


def _send_email(*, event: str, text: str, level: str, job_id: int | None,
                details: dict | None) -> dict:
    host = str(config.NOTIFY_SMTP_HOST or "").strip()
    if not host:
        raise NotificationConfigError("NOTIFY_SMTP_HOST is not set")
    recipients = _delivery_recipients()
    smtp_user = str(config.NOTIFY_SMTP_USER or "").strip()
    password = str(config.NOTIFY_SMTP_PASSWORD or "")
    if smtp_user and not password:
        raise NotificationConfigError(
            "NOTIFY_SMTP_PASSWORD is required when NOTIFY_SMTP_USER is set")
    sender = _email_sender(effective_email_from(), smtp_user)
    mode = str(config.NOTIFY_SMTP_SECURITY or "starttls").strip().lower()
    if mode not in ("starttls", "tls", "ssl", "none", "plain", "insecure"):
        raise NotificationConfigError(f"unknown NOTIFY_SMTP_SECURITY '{mode}'")
    port = max(1, int(config.NOTIFY_SMTP_PORT))
    timeout = max(1, int(config.NOTIFY_TIMEOUT_SECONDS))
    mail = _build_email(event=event, text=text, level=level, job_id=job_id,
                        details=details, sender=sender, recipients=recipients)
    context = ssl.create_default_context()
    if mode == "ssl":
        with smtplib.SMTP_SSL(host, port, timeout=timeout, context=context) as smtp:
            if smtp_user:
                smtp.login(smtp_user, password)
            smtp.send_message(mail)
    elif mode in ("starttls", "tls"):
        with smtplib.SMTP(host, port, timeout=timeout) as smtp:
            smtp.ehlo()
            smtp.starttls(context=context)
            smtp.ehlo()
            if smtp_user:
                smtp.login(smtp_user, password)
            smtp.send_message(mail)
    else:
        with smtplib.SMTP(host, port, timeout=timeout) as smtp:
            if smtp_user:
                smtp.login(smtp_user, password)
            smtp.send_message(mail)
    return {"sent": True, "channel": "email", "recipients": len(recipients)}


# ---- durable outbox -------------------------------------------------------

def _deduplicated(conn, dedupe_key: str | None, cooldown_seconds: int,
                  stamp: str) -> bool:
    if not dedupe_key or int(cooldown_seconds or 0) <= 0:
        return False
    cutoff = _add_seconds(stamp, -int(cooldown_seconds))
    row = conn.execute(
        "SELECT 1 FROM notifications WHERE dedupe_key=?"
        " AND status IN ('pending', 'sending', 'sent') AND created_at>=? LIMIT 1",
        (str(dedupe_key), cutoff)).fetchone()
    return row is not None


def _enqueue(event: str, text: str, *, level: str, job_id: int | None,
             details: dict | None, channel: str, dedupe_key: str | None,
             cooldown_seconds: int, claimed: bool, now: str | None = None) -> int | None:
    stamp = now or db.now_utc()
    conn = db.connect()
    try:
        with conn:
            if _deduplicated(conn, dedupe_key, cooldown_seconds, stamp):
                return None
            cur = conn.execute(
                "INSERT INTO notifications"
                " (event, level, message, job_id, details_json, channel, dedupe_key,"
                "  status, attempts, next_attempt_at, claimed_at, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (event, level, _redact(text), job_id,
                 json.dumps(_redact_value(details), default=str)
                 if details is not None else None,
                 channel, dedupe_key, "sending" if claimed else "pending",
                 1 if claimed else 0, None if claimed else stamp,
                 stamp if claimed else None, stamp, stamp))
            return int(cur.lastrowid)
    finally:
        conn.close()


def _claim(conn, notification_id: int, stamp: str) -> bool:
    with conn:
        cur = conn.execute(
            "UPDATE notifications SET status='sending', attempts=attempts+1,"
            " claimed_at=?, updated_at=?"
            " WHERE id=? AND status='pending'"
            " AND (next_attempt_at IS NULL OR next_attempt_at<=?)",
            (stamp, stamp, notification_id, stamp))
        return cur.rowcount == 1


def _deliver_row(notification_id: int, *, now: str | None = None,
                 already_claimed: bool = False) -> dict:
    stamp = now or db.now_utc()
    conn = db.connect()
    try:
        if not already_claimed and not _claim(conn, notification_id, stamp):
            row = conn.execute("SELECT channel FROM notifications WHERE id=?",
                               (notification_id,)).fetchone()
            if row is None:
                return {"sent": False, "channel": "", "error": "notification not found"}
            return {"sent": False, "channel": str(row[0]),
                    "error": "notification is already being delivered",
                    "notification_id": notification_id, "skipped": True}
        row = conn.execute("SELECT * FROM notifications WHERE id=?",
                           (notification_id,)).fetchone()
        if row is None:
            return {"sent": False, "channel": "", "error": "notification not found"}
        channel = str(row["channel"])
        attempts = int(row["attempts"] or 0)
        try:
            details = json.loads(row["details_json"]) if row["details_json"] else None
            result = _dispatch(
                channel, event=str(row["event"]), text=str(row["message"]),
                level=str(row["level"] or "error"), job_id=row["job_id"], details=details)
        except NotificationConfigError as exc:
            error = _redact(str(exc))
            with conn:
                conn.execute(
                    "UPDATE notifications SET status='failed', last_error=?,"
                    " next_attempt_at=NULL, claimed_at=NULL, updated_at=? WHERE id=?",
                    (error, stamp, notification_id))
            return {"sent": False, "channel": channel, "error": error, "queued": False,
                    "notification_id": notification_id, "attempts": attempts}
        except Exception as exc:  # noqa: BLE001 - notifications are best-effort
            error = _redact(str(exc))
            max_attempts = max(1, int(config.NOTIFY_MAX_ATTEMPTS))
            if attempts >= max_attempts:
                status, next_attempt_at = "failed", None
            else:
                base = max(0, int(config.NOTIFY_RETRY_BASE_SECONDS))
                cap = max(1, int(config.NOTIFY_RETRY_MAX_SECONDS))
                delay = min(base * (2 ** max(0, attempts - 1)), cap) if base else 0
                status = "pending"
                next_attempt_at = _add_seconds(stamp, delay)
            with conn:
                conn.execute(
                    "UPDATE notifications SET status=?, last_error=?, next_attempt_at=?,"
                    " claimed_at=NULL, updated_at=? WHERE id=?",
                    (status, error, next_attempt_at, stamp, notification_id))
            return {
                "sent": False, "channel": channel, "error": error,
                "queued": status == "pending", "will_retry": status == "pending",
                "notification_id": notification_id, "attempts": attempts,
                "next_attempt_at": next_attempt_at,
            }
        with conn:
            conn.execute(
                "UPDATE notifications SET status='sent', sent_at=?, updated_at=?,"
                " last_error=NULL, next_attempt_at=NULL, claimed_at=NULL WHERE id=?",
                (stamp, stamp, notification_id))
        return result
    finally:
        conn.close()


def send(event: str, message: str, *, level: str = "error", job_id: int | None = None,
         details: dict | None = None, dedupe_key: str | None = None,
         cooldown_seconds: int = 0, deliver_now: bool = True) -> dict:
    """Queue one notification; optionally attempt delivery immediately.

    Web routes pass ``deliver_now=False`` so SMTP latency never blocks an HTTP request —
    the worker dispatcher delivers the pending row within seconds.
    """
    name = _channel_name()
    if name in ("", "none", "off"):
        return {"sent": False, "channel": "none", "skipped": True}
    if name in ("email", "smtp") and not _email_event_allowed(event):
        return {"sent": False, "channel": name, "skipped": True, "filtered": True,
                "event": event}
    text = message if message.startswith("[Dumm-E]") else f"[Dumm-E] {message}"
    stamp = db.now_utc()
    try:
        notification_id = _enqueue(
            event, text, level=level, job_id=job_id, details=details, channel=name,
            dedupe_key=dedupe_key, cooldown_seconds=cooldown_seconds,
            claimed=bool(deliver_now), now=stamp)
    except Exception:  # noqa: BLE001 - DB outage: fall back to a direct best-effort send
        if not deliver_now:
            return {"sent": False, "channel": name, "queued": False,
                    "error": "notification store unavailable"}
        try:
            return _dispatch(name, event=event, text=text, level=level, job_id=job_id,
                             details=details)
        except Exception as exc:  # noqa: BLE001
            return {"sent": False, "channel": name, "error": _redact(str(exc))}
    if notification_id is None:
        return {"sent": False, "channel": name, "skipped": True, "deduplicated": True}
    if not deliver_now:
        return {"sent": False, "channel": name, "queued": True, "pending": True,
                "notification_id": notification_id}
    return _deliver_row(notification_id, now=stamp, already_claimed=True)


def prune_outbox(*, days: int | None = None, now: str | None = None,
                 conn=None) -> int:
    """Delete old sent/failed outbox rows; 0 days disables pruning."""
    retention_days = int(config.NOTIFY_RETENTION_DAYS if days is None else days)
    if retention_days <= 0:
        return 0
    stamp = _parse(now or db.now_utc())
    cutoff = (stamp - dt.timedelta(days=retention_days)).strftime(config.UTC_FORMAT)
    owned = conn is None
    active = conn
    try:
        if active is None:
            active = db.connect()
        with active:
            cur = active.execute(
                "DELETE FROM notifications WHERE status IN ('sent', 'failed')"
                " AND COALESCE(sent_at, updated_at, created_at) < ?", (cutoff,))
            return int(cur.rowcount or 0)
    finally:
        if owned and active is not None:
            active.close()


def deliver_pending(*, limit: int | None = None, now: str | None = None) -> list[dict]:
    """Deliver due queued notifications (called by the worker background dispatcher)."""
    stamp = now or db.now_utc()
    try:
        prune_outbox(now=stamp)
    except Exception:  # noqa: BLE001 - retention is best-effort
        pass
    if not enabled():
        return []
    max_rows = max(1, int(limit if limit is not None else config.NOTIFY_FLUSH_LIMIT))
    conn = db.connect()
    try:
        stale_cutoff = _add_seconds(
            stamp, -max(60, int(config.NOTIFY_STALE_SENDING_SECONDS)))
        with conn:
            conn.execute(
                "UPDATE notifications SET status='pending', claimed_at=NULL,"
                " next_attempt_at=?, updated_at=?"
                " WHERE status='sending' AND (claimed_at IS NULL OR claimed_at<=?)",
                (stamp, stamp, stale_cutoff))
        rows = conn.execute(
            "SELECT id FROM notifications WHERE status='pending'"
            " AND (next_attempt_at IS NULL OR next_attempt_at<=?)"
            " ORDER BY id LIMIT ?", (stamp, max_rows)).fetchall()
        ids = [int(row[0]) for row in rows]
    finally:
        conn.close()
    results: list[dict] = []
    for notification_id in ids:
        result = _deliver_row(notification_id, now=stamp)
        if not result.get("skipped"):
            results.append(result)
    return results


def recent_notifications(*, limit: int = 15, conn=None) -> list[dict]:
    """Newest outbox rows for the Settings delivery history (never raises)."""
    count = min(50, max(1, int(limit)))
    owned = conn is None
    active = conn
    try:
        if active is None:
            active = db.connect()
        rows = active.execute(
            "SELECT id, event, level, message, status, channel, attempts, last_error,"
            " created_at, updated_at, sent_at, next_attempt_at"
            " FROM notifications ORDER BY id DESC LIMIT ?", (count,)).fetchall()
        out = []
        for row in rows:
            item = {
                "id": int(row[0]), "event": str(row[1] or ""),
                "level": str(row[2] or ""), "message": str(row[3] or ""),
                "status": str(row[4] or ""), "channel": str(row[5] or ""),
                "attempts": int(row[6] or 0),
                "last_error": str(row[7]) if row[7] is not None else None,
                "created_at": row[8], "updated_at": row[9], "sent_at": row[10],
                "next_attempt_at": row[11],
            }
            out.append(item)
        return out
    except Exception:  # noqa: BLE001
        return []
    finally:
        if owned and active is not None:
            active.close()


def retry_failed_notifications(*, ids=None, conn=None, now: str | None = None) -> int:
    """Requeue failed outbox rows (all failed, or just the supplied ids)."""
    stamp = now or db.now_utc()
    owned = conn is None
    active = conn
    wanted = [int(value) for value in (ids or [])]
    try:
        if active is None:
            active = db.connect()
        with active:
            if wanted:
                placeholders = ",".join("?" * len(wanted))
                cur = active.execute(
                    f"UPDATE notifications SET status='pending', attempts=0,"
                    f" next_attempt_at=?, claimed_at=NULL, last_error=NULL, updated_at=?"
                    f" WHERE status='failed' AND id IN ({placeholders})",
                    [stamp, stamp, *wanted])
            else:
                cur = active.execute(
                    "UPDATE notifications SET status='pending', attempts=0,"
                    " next_attempt_at=?, claimed_at=NULL, last_error=NULL, updated_at=?"
                    " WHERE status='failed'", (stamp, stamp))
            return int(cur.rowcount or 0)
    except Exception:  # noqa: BLE001
        return 0
    finally:
        if owned and active is not None:
            active.close()


def queue_summary(*, conn=None) -> dict:
    """Delivery queue counts for Settings/diagnostics."""
    name = _channel_name()
    owned = conn is None
    active = conn
    counts = {"pending": 0, "sending": 0, "sent": 0, "failed": 0}
    last_error = None
    last_sent_at = None
    last_failed_at = None
    try:
        if active is None:
            active = db.connect()
        for row in active.execute(
                "SELECT status, COUNT(*) AS n FROM notifications GROUP BY status"):
            if row[0] in counts:
                counts[str(row[0])] = int(row[1])
        last = active.execute(
            "SELECT last_error FROM notifications WHERE status='failed'"
            " AND last_error IS NOT NULL ORDER BY id DESC LIMIT 1").fetchone()
        last_error = str(last[0]) if last else None
        sent = active.execute(
            "SELECT MAX(sent_at) FROM notifications WHERE status='sent'").fetchone()
        last_sent_at = str(sent[0]) if sent and sent[0] else None
        failed = active.execute(
            "SELECT MAX(updated_at) FROM notifications WHERE status='failed'").fetchone()
        last_failed_at = str(failed[0]) if failed and failed[0] else None
    except Exception:  # noqa: BLE001 - diagnostics must never fail
        pass
    finally:
        if owned and active is not None:
            active.close()
    return {
        "channel": name,
        "enabled": enabled(),
        "pending": counts["pending"] + counts["sending"],
        "sent": counts["sent"],
        "failed": counts["failed"],
        "last_error": last_error,
        "last_sent_at": last_sent_at,
        "last_failed_at": last_failed_at,
    }
