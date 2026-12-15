"""Failure and rollback notifications (M10 / D8): Slack, Discord, generic webhook or Telegram.

Best-effort only: sending never raises and never blocks a job. Configure ``NOTIFY_CHANNEL`` and
the matching URL/token in ``.env``. Secrets are redacted from returned errors.
"""
from __future__ import annotations

import requests

import config


def send(event: str, message: str, *, level: str = "error", job_id: int | None = None,
         details: dict | None = None) -> dict:
    name = str(config.NOTIFY_CHANNEL or "none").strip().lower()
    if name in ("", "none", "off"):
        return {"sent": False, "channel": "none", "skipped": True}
    text = message if message.startswith("[Dumm-E]") else f"[Dumm-E] {message}"
    url = ""
    try:
        if name in ("webhook", "slack", "discord"):
            url = str(config.NOTIFY_WEBHOOK_URL or "").strip()
            if not url:
                raise ValueError("NOTIFY_WEBHOOK_URL is not set")
            if name == "slack":
                payload = {"text": text}
            elif name == "discord":
                payload = {"content": text}
            else:
                payload = {"text": text, "event": event, "level": level,
                           "job_id": job_id, "details": details or {}}
            response = requests.post(url, json=payload,
                                     timeout=config.NOTIFY_TIMEOUT_SECONDS)
        elif name == "telegram":
            token = str(config.NOTIFY_TELEGRAM_TOKEN or "").strip()
            chat_id = str(config.NOTIFY_TELEGRAM_CHAT_ID or "").strip()
            if not token or not chat_id:
                raise ValueError(
                    "NOTIFY_TELEGRAM_TOKEN and NOTIFY_TELEGRAM_CHAT_ID are required")
            url = f"https://api.telegram.org/bot{token}/sendMessage"
            response = requests.post(url, json={"chat_id": chat_id, "text": text},
                                     timeout=config.NOTIFY_TIMEOUT_SECONDS)
        else:
            raise ValueError(f"unknown NOTIFY_CHANNEL '{name}'")
        response.raise_for_status()
        return {"sent": True, "channel": name, "status_code": response.status_code}
    except Exception as exc:  # noqa: BLE001 - notifications are always best-effort
        error = str(exc)
        for secret in (str(config.NOTIFY_TELEGRAM_TOKEN or ""), url):
            if secret:
                error = error.replace(secret, "***")
        return {"sent": False, "channel": name, "error": error}
