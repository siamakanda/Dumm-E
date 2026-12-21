"""Structured web/security JSONL log (`logs/web.jsonl`).

One JSON object per line with `ts`, `level`, `event` and request context (`request_id`,
`method`, `path`, `status`, `actor`, `ip`). Never log form bodies, passwords, cookies or tokens;
free-text error/traceback fields are redacted and length-capped.
"""
from __future__ import annotations

import json
import threading
import traceback
from pathlib import Path

import config
import db

_WRITE_LOCK = threading.Lock()
_SECRET_ATTRS = ("PASSWORD", "WEB_PASSWORD_HASH", "WEB_SECRET_KEY",
                 "NOTIFY_WEBHOOK_URL", "NOTIFY_TELEGRAM_TOKEN", "NOTIFY_SMTP_PASSWORD")
_MAX_TEXT = 4000


def _scrub(text) -> str:
    cleaned = str(text or "")
    for attr in _SECRET_ATTRS:
        secret = str(getattr(config, attr, "") or "")
        if len(secret) >= 4 and secret in cleaned:
            cleaned = cleaned.replace(secret, "***")
    return cleaned


def redact(text) -> str:
    """Remove configured secret values from free text and cap its length."""
    return _scrub(text)[:_MAX_TEXT]


def format_exception(exc: BaseException) -> str:
    """A redacted, bounded traceback string for server errors."""
    try:
        lines = traceback.format_exception(type(exc), exc, exc.__traceback__)
    except Exception:  # noqa: BLE001 - logging must never raise
        lines = [f"{type(exc).__name__}: {exc}"]
    text = _scrub("".join(lines))
    if len(text) <= _MAX_TEXT:
        return text
    head = _MAX_TEXT // 2
    return text[:head] + "\n... (truncated) ...\n" + text[-(_MAX_TEXT - head):]


def emit(event: str, *, level: str = "info", message: str | None = None, **fields) -> dict:
    """Append one structured web event; logging failures never interrupt a request."""
    record: dict = {"ts": db.now_utc(), "level": str(level).lower(), "event": str(event)}
    if message:
        record["message"] = redact(message)
    for key, value in fields.items():
        if value is not None:
            record[key] = value
    path = Path(config.WEB_LOG)
    try:
        with _WRITE_LOCK:
            _rotate_if_needed(path)
            config.append_jsonl(path, record)
    except OSError:
        pass
    return record


def request_metadata(request) -> dict:
    """Correlation/actor fields for a request, read safely."""
    from webapp.routes.auth import _client_ip

    meta: dict = {}
    try:
        meta["request_id"] = getattr(request.state, "request_id", None)
    except Exception:  # noqa: BLE001
        meta["request_id"] = None
    try:
        meta["method"] = request.method
        meta["path"] = request.url.path
    except Exception:  # noqa: BLE001
        pass
    try:
        meta["actor"] = request.session.get("user")
    except Exception:  # noqa: BLE001
        meta["actor"] = None
    try:
        meta["ip"] = _client_ip(request)
    except Exception:  # noqa: BLE001
        meta["ip"] = None
    return {key: value for key, value in meta.items() if value is not None}


def emit_request(event: str, request, *, level: str = "info", **fields) -> dict:
    """Emit an event carrying request metadata; explicit `fields` take precedence."""
    data = request_metadata(request)
    data.update({key: value for key, value in fields.items() if value is not None})
    return emit(event, level=level, **data)


def _rotation_count() -> int:
    try:
        return max(1, int(getattr(config, "WEB_LOG_ROTATIONS", 3) or 1))
    except (TypeError, ValueError):
        return 1


def _segment_paths(target: Path) -> list[Path]:
    count = _rotation_count()
    return [Path(f"{target}.{index}") for index in range(count, 0, -1)] + [target]


def _rotate_if_needed(path: Path) -> None:
    limit = int(config.WEB_LOG_MAX_BYTES)
    if limit <= 0:
        return
    try:
        size = path.stat().st_size
    except OSError:
        return
    if size < limit:
        return
    count = _rotation_count()
    try:
        if count <= 1:
            backup = path.with_name(path.name + ".1")
            backup.unlink(missing_ok=True)
            path.rename(backup)
            return
        path.with_name(f"{path.name}.{count}").unlink(missing_ok=True)
        for index in range(count - 1, 0, -1):
            source = path.with_name(f"{path.name}.{index}")
            if source.exists():
                source.replace(path.with_name(f"{path.name}.{index + 1}"))
        path.replace(path.with_name(path.name + ".1"))
    except OSError:
        pass


def records(*, path: str | Path | None = None, include_rotated: bool = True) -> list[dict]:
    """All parsed records in chronological order (rotated segments then current)."""
    target = Path(path or config.WEB_LOG)
    sources = _segment_paths(target) if include_rotated else [target]
    out: list[dict] = []
    for source in sources:
        if not source.is_file():
            continue
        try:
            lines = source.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict):
                out.append(item)
    return out


def tail(limit: int = 20, *, path: str | Path | None = None) -> list[dict]:
    """Newest ``limit`` parsed records, newest first (malformed lines are skipped)."""
    ordered = records(path=path, include_rotated=True)
    return list(reversed(ordered))[:max(1, int(limit))]
