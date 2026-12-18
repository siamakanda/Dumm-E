"""Append-only intent log for portal mutations (PROJECT_PLAN I5).

The one dangerous window is a process that dies **after** the switch created a deck but
**before** the response was saved: a plain re-run would create a second deck. Writing a
``pending`` intent first, and reading it back on the next run, closes that window.
"""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import config


def record(kind: str, key: str, *, status: str, request=None, response=None) -> None:
    """Append one intent line. A failure to log must never fail the run."""
    entry = {
        "ts": dt.datetime.now(dt.timezone.utc).strftime(config.UTC_FORMAT),
        "kind": str(kind),
        "key": str(key),
        "status": status,
    }
    if request is not None:
        entry["request"] = request
    if response is not None:
        entry["response"] = response
    try:
        config.append_jsonl(config.OPERATIONS_LOG, entry)
    except OSError:
        pass


def owns_deck(deck_id) -> bool:
    """True when a recorded done ``create_deck`` intent has this deck id.

    Rollback uses this before deleting a deck, so a deck that existed before Dumm-E (a reused
    command-line deck) is never destroyed.
    """
    try:
        target = int(deck_id)
    except (TypeError, ValueError):
        return False
    path = Path(config.OPERATIONS_LOG)
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if entry.get("kind") != "create_deck" or entry.get("status") != "done":
            continue
        response = entry.get("response")
        if not isinstance(response, dict):
            continue
        try:
            if int(response.get("id")) == target:
                return True
        except (TypeError, ValueError):
            continue
    return False


def pending(kind: str, key: str) -> dict | None:
    """The last intent for ``(kind, key)`` when it is still ``pending``, else ``None``."""
    entries = _entries(kind, key)
    if entries and entries[-1].get("status") == "pending":
        return entries[-1]
    return None


def _entries(kind: str, key: str) -> list[dict]:
    path = Path(config.OPERATIONS_LOG)
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    matched: list[dict] = []
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if entry.get("kind") == kind and entry.get("key") == key:
            matched.append(entry)
    return matched
