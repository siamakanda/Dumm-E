"""Install/remove the hourly Windows Task Scheduler job (no third-party imports).

Usable from the terminal menu and from ``install.bat``:
    python scheduler.py install
    python scheduler.py remove
    python scheduler.py status
"""
from __future__ import annotations

import datetime as dt
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TASK_NAME = "Dumm-E Assignments"


def installed() -> bool | None:
    """True/False when we can ask Task Scheduler, ``None`` elsewhere (e.g. Linux)."""
    status = task_status()
    return None if status is None else status["installed"]


def task_status() -> dict | None:
    """What Task Scheduler says about the worker: install state, last run, last result, next run.

    ``installed()`` only proves the task is *registered*, which stays true for a task that is
    disabled or has failed every single run. This reads the rest so the UI can say whether the
    worker is actually working.
    """
    if os.name != "nt":
        return None
    try:
        result = _run(["schtasks", "/Query", "/TN", TASK_NAME, "/V", "/FO", "LIST"])
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return {"installed": False, "enabled": False, "last_run": None,
                "last_result": None, "next_run": None, "interactive_only": None}
    fields = _fields(result.stdout or "")
    state = fields.get("Scheduled Task State", "").strip().lower()
    code = fields.get("Last Result", "").strip()
    return {
        "installed": True,
        "enabled": state == "enabled",
        "last_run": _timestamp(fields.get("Last Run Time", "")),
        "last_result": int(code) if code.lstrip("-").isdigit() else None,
        "next_run": _timestamp(fields.get("Next Run Time", "")),
        "interactive_only": "interactive" in fields.get("Logon Mode", "").lower(),
    }


def _fields(output: str) -> dict[str, str]:
    """Parse ``Key:   value`` lines from ``schtasks /V /FO LIST``."""
    fields: dict[str, str] = {}
    for line in output.splitlines():
        key, sep, value = line.partition(":")
        if sep:
            fields[key.strip()] = value.strip()
    return fields


def _timestamp(value: str) -> str | None:
    """``12/8/2026 12:00:01 AM`` -> ISO, or ``None`` for "N/A"."""
    text = " ".join(str(value).split())
    if not text or text.lower().startswith("n/a"):
        return None
    for fmt in ("%m/%d/%Y %I:%M:%S %p", "%m/%d/%Y %I:%M %p"):
        try:
            return dt.datetime.strptime(text, fmt).isoformat()
        except ValueError:
            continue
    return None


def install() -> None:
    """Register the hourly task that runs ``run.bat --run-scheduled``."""
    if os.name != "nt":
        raise RuntimeError("the hourly worker is a Windows Task Scheduler task")
    worker = str(ROOT / "run.bat")
    result = _run([
        "schtasks", "/Create", "/F", "/TN", TASK_NAME,
        "/SC", "HOURLY", "/MO", "1", "/ST", "00:00",
        "/TR", f'"{worker}" --run-scheduled',
    ])
    if result.returncode != 0:
        raise RuntimeError(_message(result) or "could not install the scheduled task")


def remove() -> None:
    """Remove the hourly task."""
    if os.name != "nt":
        raise RuntimeError("the hourly worker is a Windows Task Scheduler task")
    result = _run(["schtasks", "/Delete", "/F", "/TN", TASK_NAME])
    if result.returncode != 0:
        raise RuntimeError(_message(result) or "could not remove the scheduled task")


def _run(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True, timeout=60)


def _message(result: subprocess.CompletedProcess) -> str:
    return (result.stderr or result.stdout or "").strip()


def worker_health(status: dict | None) -> tuple[str, str]:
    """``(level, message)`` where level is ok/warn/fail/unknown - shared by the UI and the CLI."""
    if status is None:
        return "unknown", "only supported on Windows"
    if not status["installed"]:
        return "warn", "not installed - due assignments will not run"
    if not status["enabled"]:
        return "fail", "installed but disabled in Task Scheduler"
    if status["last_run"] is None:
        return "warn", "has not run yet"
    if status["last_result"] not in (0, None):
        return "fail", f"last run failed (code {status['last_result']})"
    return "ok", f"ran {_ago(status['last_run'])}"


def _ago(iso: str | None) -> str:
    """A short 'x minutes ago' so a stale worker is obvious at a glance."""
    if not iso:
        return "never"
    try:
        when = dt.datetime.fromisoformat(iso)
    except ValueError:
        return iso
    delta = dt.datetime.now() - when
    minutes = int(delta.total_seconds() // 60)
    if minutes < 1:
        return "just now"
    if minutes < 60:
        return f"{minutes}m ago"
    hours = minutes // 60
    if hours < 24:
        return f"{hours}h ago"
    return f"{hours // 24}d ago"


def main(argv: list[str] | None = None) -> int:
    action = (argv if argv is not None else sys.argv[1:]) or ["install"]
    try:
        if action[0].lower() == "remove":
            remove()
            print(f"Removed '{TASK_NAME}'.")
        elif action[0].lower() == "install":
            install()
            print(f"Installed '{TASK_NAME}' - runs hourly.")
        elif action[0].lower() == "status":
            status = task_status()
            level, message = worker_health(status)
            print(f"'{TASK_NAME}': {message}")
            if status and status["next_run"]:
                print(f"Next run: {status['next_run']}")
            return 0 if level == "ok" else 1
        else:
            print("usage: scheduler.py [install|remove|status]")
            return 2
    except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
