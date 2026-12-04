"""Tiny JSON store for last-used choices (data/state.json)."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import config


def _path() -> Path:
    return Path(config.STATE_FILE)


def load() -> dict[str, Any]:
    """Read the state file, returning an empty dict when it is missing or unreadable."""
    try:
        return json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def get(key: str, default: Any = None) -> Any:
    return load().get(key, default)


def set_value(key: str, value: Any) -> None:
    """Merge one key into the state file (best-effort; never raises on write errors)."""
    data = load()
    data[key] = value
    try:
        _path().parent.mkdir(parents=True, exist_ok=True)
        _path().write_text(json.dumps(data, indent=2), encoding="utf-8")
    except OSError:
        pass
