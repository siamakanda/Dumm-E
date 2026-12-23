"""Install, remove and inspect the continuous Linux systemd worker.

This is a thin facade over ``systemd_timer`` so the control panel, the CLI and the self-check all
ask one place. There is deliberately only one supported supervisor: a systemd service running
``dumm_e.py --worker``. No Task Scheduler, no cron mode, no per-user interval setting.

    python scheduler.py install
    python scheduler.py remove
    python scheduler.py status
"""
from __future__ import annotations

import datetime as dt
import sys
from pathlib import Path

import systemd_timer

ROOT = Path(__file__).resolve().parent
SERVICE = systemd_timer.SERVICE_FILE


def backend() -> str:
    """``systemd`` when this host has a usable systemctl, otherwise ``unsupported``."""
    return "systemd" if systemd_timer.available() else "unsupported"


def installed() -> bool | None:
    """True/False from systemd, or ``None`` when there is no scheduler to ask."""
    status = task_status()
    return None if status is None else bool(status["installed"])


def task_status() -> dict | None:
    """Install/enable/active/exit state of the worker unit, or ``None`` without systemd."""
    if backend() != "systemd":
        return None
    return systemd_timer.task_status()


def install() -> None:
    """Write, enable and start the continuous worker service."""
    if backend() != "systemd":
        raise RuntimeError(
            "systemd is not available on this host - the worker runs as a systemd user or "
            "system service; there is no Task Scheduler/cron backend")
    systemd_timer.install(ROOT)


def remove() -> None:
    """Stop, disable and delete the worker unit."""
    if backend() != "systemd":
        raise RuntimeError("systemd is not available on this host, so there is nothing to remove")
    systemd_timer.remove()


def worker_health(status: dict | None) -> tuple[str, str]:
    """``(level, message)`` where level is ok/warn/fail/unknown."""
    if status is None:
        return "unknown", "no systemd scheduler on this host - run dumm_e.py --worker manually"
    if status.get("error"):
        return "fail", status["error"]
    if not status["installed"]:
        return "warn", "not installed - due assignments will not run"
    if not status["enabled"]:
        return "fail", "installed but disabled - systemctl --user enable " + SERVICE
    if status.get("interactive_only"):
        return "warn", "stops at logout - run loginctl enable-linger"
    if status["last_run"] is None:
        return "warn", "has not run yet"
    if status.get("last_result") == 267009:
        return "ok", "still running"
    if status["last_result"] not in (0, None):
        return "fail", f"last run failed (exit {status['last_result']})"
    return "ok", f"ran {_ago(status['last_run'])}"


def _ago(iso: str | None) -> str:
    """A short 'x minutes ago' so a stale worker is obvious at a glance."""
    if not iso:
        return "never"
    try:
        when = dt.datetime.fromisoformat(iso)
    except ValueError:
        return iso
    if when.tzinfo is not None:
        when = when.astimezone().replace(tzinfo=None)
    minutes = int((dt.datetime.now() - when).total_seconds() // 60)
    if minutes < 1:
        return "just now"
    if minutes < 60:
        return f"{minutes}m ago"
    hours = minutes // 60
    if hours < 24:
        return f"{hours}h ago"
    return f"{hours // 24}d ago"


def main(argv: list[str] | None = None) -> int:
    args = list(argv if argv is not None else sys.argv[1:])
    action = (args or ["install"])[0].lower()
    try:
        if action == "install":
            install()
            print(f"Installed '{SERVICE}' - continuous worker.")
            print("A user service stops at logout unless lingering is on.")
            print("To keep it running after logout:  loginctl enable-linger $USER")
        elif action == "remove":
            remove()
            print(f"Removed '{SERVICE}'.")
        elif action == "status":
            status = task_status()
            level, message = worker_health(status)
            print(f"'{SERVICE}': {message}")
            if status and status.get("last_run"):
                print(f"Last start: {status['last_run']}")
            return 0 if level == "ok" else 1
        else:
            print("usage: scheduler.py [install|remove|status]")
            return 2
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
