"""Install/remove the hourly Windows Task Scheduler job (no third-party imports).

Usable from the terminal menu and from ``install.bat``:
    python scheduler.py install
    python scheduler.py remove
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TASK_NAME = "Dumm-E Assignments"


def installed() -> bool | None:
    """True/False when we can ask Task Scheduler, ``None`` elsewhere (e.g. Linux)."""
    if os.name != "nt":
        return None
    try:
        result = _run(["schtasks", "/Query", "/TN", TASK_NAME])
    except (OSError, subprocess.SubprocessError):
        return None
    return result.returncode == 0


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


def main(argv: list[str] | None = None) -> int:
    action = (argv if argv is not None else sys.argv[1:]) or ["install"]
    try:
        if action[0].lower() == "remove":
            remove()
            print(f"Removed '{TASK_NAME}'.")
        elif action[0].lower() == "install":
            install()
            print(f"Installed '{TASK_NAME}' - runs hourly.")
        else:
            print("usage: scheduler.py [install|remove]")
            return 2
    except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
