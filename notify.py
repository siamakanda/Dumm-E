"""Failure, rollback and portal-health notifications (M10 / D8).

Channels: Slack, Discord, generic webhook, Telegram, or SMTP email. Every notification is
recorded in the SQLite ``notifications`` outbox before delivery; an immediate attempt is made,
and transient failures retry with exponential backoff in the worker. Sending is best-effort:
it never raises and never blocks a job. Secrets are redacted from errors, subjects and bodies.
"""
from __future__ import annotations

import datetime as dt
import json
import smtplib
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


def _build_email(*, event: str, text: str, level: str, job_id: int | None,
                 details: dict | None, sender: str, recipients: list[str]) -> EmailMessage:
    prefix = str(config.NOTIFY_EMAIL_SUBJECT_PREFIX or "[Dumm-E]").strip() or "[Dumm-E]"
    redacted_text = _redact(text)
    summary = " ".join(redacted_text.split())
    if summary.startswith(prefix):
        summary = summary[len(prefix):].strip()
    subject = f"{prefix} {str(event or 'notification').replace('_', ' ')}".strip()
    if summary:
        subject = f"{subject}: {summary[:90]}"
    lines = [redacted_text, "", f"Event: {event}", f"Level: {level}"]
    if job_id is not None:
        lines.append(f"Job: #{job_id}")
    if details:
        lines += ["", "Details:", json.dumps(details, indent=2, sort_keys=True, default=str)]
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
    recipients = _email_recipients(config.NOTIFY_EMAIL_TO)
    smtp_user = str(config.NOTIFY_SMTP_USER or "").strip()
    password = str(config.NOTIFY_SMTP_PASSWORD or "")
    if smtp_user and not password:
        raise NotificationConfigError(
            "NOTIFY_SMTP_PASSWORD is required when NOTIFY_SMTP_USER is set")
    sender = _email_sender(config.NOTIFY_EMAIL_FROM, smtp_user)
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
         cooldown_seconds: int = 0) -> dict:
    """Queue + attempt one notification immediately; transient failures retry in the background."""
    name = _channel_name()
    if name in ("", "none", "off"):
        return {"sent": False, "channel": "none", "skipped": True}
    text = message if message.startswith("[Dumm-E]") else f"[Dumm-E] {message}"
    stamp = db.now_utc()
    try:
        notification_id = _enqueue(
            event, text, level=level, job_id=job_id, details=details, channel=name,
            dedupe_key=dedupe_key, cooldown_seconds=cooldown_seconds, claimed=True,
            now=stamp)
    except Exception:  # noqa: BLE001 - DB outage: fall back to a direct best-effort send
        try:
            return _dispatch(name, event=event, text=text, level=level, job_id=job_id,
                             details=details)
        except Exception as exc:  # noqa: BLE001
            return {"sent": False, "channel": name, "error": _redact(str(exc))}
    if notification_id is None:
        return {"sent": False, "channel": name, "skipped": True, "deduplicated": True}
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


def queue_summary(*, conn=None) -> dict:
    """Delivery queue counts for Settings/diagnostics."""
    name = _channel_name()
    owned = conn is None
    active = conn
    counts = {"pending": 0, "sending": 0, "sent": 0, "failed": 0}
    last_error = None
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
    }
