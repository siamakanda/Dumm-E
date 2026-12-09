"""The cold-start check: does this install have what it needs to do anything at all?

A fresh clone has only ``.env.example``: no credentials, and often no ``inbox/``. Without this
the user discovers that several prompts deep, *after* choosing a trunk, as a one-line error.
Checking at launch turns that into a plain "here is what is missing, press Enter to fix it".
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import config
from inputs import scan_folder

OK = "ok"
WARN = "warn"
FAIL = "fail"


@dataclass(frozen=True)
class Setup:
    """One prerequisite, whether it is satisfied, and what to do about it."""

    name: str
    level: str
    detail: str


def check() -> list[Setup]:
    """Every prerequisite the app cannot function without."""
    return [_credentials(), _inbox()]


def missing_credentials() -> bool:
    """True when the portal login cannot possibly work yet."""
    return not (str(config.USERNAME).strip() and str(config.PASSWORD).strip())


def blocking(checks: list[Setup] | None = None) -> bool:
    """True when something prevents a real run (only a fail counts; a warn does not)."""
    entries = check() if checks is None else checks
    return any(entry.level == FAIL for entry in entries)


def _credentials() -> Setup:
    """Where the credentials stand, and what to edit when they are missing.

    The message names the exact file: there is no in-app login, so the fix is an edit, and the
    detail has to carry the path or it is not actionable.
    """
    if not missing_credentials():
        return Setup("Portal login", OK, f"credentials found for {config.USERNAME}")
    env = Path(config.ENV_FILE)
    if not env.is_file():
        return Setup("Portal login", FAIL,
                     f"no .env file - copy {env.with_name('.env.example')} to {env.name}")
    return Setup("Portal login", FAIL,
                 f"PORTAL_USERNAME / PORTAL_PASSWORD are blank in {env} - edit it and set both")


def _inbox() -> Setup:
    inbox = Path(config.INBOX_DIR)
    if not inbox.is_dir():
        return Setup("Inbox", WARN, f"{inbox} is missing - it will be created on first use")
    try:
        count = len(scan_folder(inbox))
    except OSError:
        return Setup("Inbox", WARN, f"{inbox} cannot be read")
    if count:
        return Setup("Inbox", OK, f"{count} deck file(s) waiting")
    return Setup("Inbox", OK, f"empty, ready at {inbox}")
