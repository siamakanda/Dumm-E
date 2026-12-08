"""Install/remove the assignment worker, on either platform (no third-party imports).

Two backends behind one interface, so the control panel and the CLI never branch on OS:

    Windows  ``schtasks``            -> ``run.bat --run-scheduled``
    Linux    systemd user timer      -> ``dumm_e.py --run-scheduled`` (see ``systemd_timer.py``)

Both accept the same configurable interval (see ``worker_schedule.py``), defaulting to whatever
the panel last saved.

Usable from the terminal menu and from ``install.bat`` / ``install.sh``:
    python scheduler.py install [--interval 15]
    python scheduler.py remove
    python scheduler.py status
"""
from __future__ import annotations

import datetime as dt
import os
import subprocess
import sys
from pathlib import Path

import config
import state
import systemd_timer
import worker_schedule

ROOT = Path(__file__).resolve().parent
TASK_NAME = "Dumm-E Assignments"


def backend() -> str:
    """``windows`` / ``systemd`` / ``unsupported`` - the one place that decides."""
    if os.name == "nt":
        return "windows"
    if systemd_timer.available():
        return "systemd"
    return "unsupported"


def installed() -> bool | None:
    """True/False when we can ask the platform scheduler, ``None`` when there is none."""
    status = task_status()
    return None if status is None else status["installed"]


def task_status() -> dict | None:
    """What the platform says about the worker: install state, last run, last result, next run.

    ``installed()`` only proves the job is *registered*, which stays true for a job that is
    disabled or has failed every single run. This reads the rest so the UI can say whether the
    worker is actually working.
    """
    if backend() == "systemd":
        return systemd_timer.task_status()
    if os.name != "nt":
        return None
    try:
        result = _run(["schtasks", "/Query", "/TN", TASK_NAME, "/V", "/FO", "LIST"])
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return {"installed": False, "enabled": False, "last_run": None,
                "last_result": None, "next_run": None, "interactive_only": None,
                "interval_minutes": None}
    fields = _fields(result.stdout or "")
    state_text = fields.get("Scheduled Task State", "").strip().lower()
    code = fields.get("Last Result", "").strip()
    return {
        "installed": True,
        "enabled": state_text == "enabled",
        "last_run": _timestamp(fields.get("Last Run Time", "")),
        "last_result": int(code) if code.lstrip("-").isdigit() else None,
        "next_run": _timestamp(fields.get("Next Run Time", "")),
        "interactive_only": "interactive" in fields.get("Logon Mode", "").lower(),
        "interval_minutes": _schtasks_interval(fields),
    }


def _schtasks_interval(fields: dict[str, str]) -> int | None:
    """The interval Task Scheduler is actually using, read from ``Repeat: Every``.

    Real output looks like ``0 Hour(s), 15 Minute(s)`` or ``1 Hour(s), 0 Minute(s)``, so the
    hours and minutes are added rather than parsed as a single number.
    """
    every = fields.get("Repeat: Every", "").strip()
    if not every:
        return None
    hours = worker_schedule.leading_int(every) or 0
    minutes = 0
    after = every.partition(",")[2] or ""
    if after:
        minutes = worker_schedule.leading_int(after) or 0
    total = hours * 60 + minutes
    return worker_schedule.normalise(total) if total else None


def _fields(output: str) -> dict[str, str]:
    """Parse ``Key:   value`` lines from ``schtasks /V /FO LIST``.

    Some keys contain a colon themselves (``Repeat: Every:``), so the key is matched against
    the known set of prefixes instead of blindly splitting on the first colon.
    """
    fields: dict[str, str] = {}
    for line in output.splitlines():
        key, sep, value = _split_field(line)
        if sep:
            fields[key.strip()] = value.strip()
    return fields


def _split_field(line: str) -> tuple[str, str, str]:
    """Split ``Key: value``, preferring a known colon-bearing key when the line has one."""
    for prefix in ("Repeat: Every", "Repeat: Until"):
        if line.startswith(prefix + ":"):
            return prefix, ":", line[len(prefix) + 1:]
    return line.partition(":")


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


def install(interval_minutes: int | None = None) -> None:
    """Register the worker with whichever scheduler this host has, at the chosen interval."""
    minutes = worker_schedule.normalise(
        interval_minutes if interval_minutes is not None else configured_interval())
    if backend() == "systemd":
        systemd_timer.install(ROOT, on_calendar=worker_schedule.on_calendar(minutes))
        _remember_interval(minutes)
        return
    if os.name != "nt":
        raise RuntimeError(
            "no scheduler on this host: install systemd, or add a crontab entry running "
            "`python dumm_e.py --run-scheduled`"
        )
    worker = str(ROOT / "run.bat")
    result = _run([
        "schtasks", "/Create", "/F", "/TN", TASK_NAME,
        *worker_schedule.schtasks_args(minutes),
        "/ST", "00:00",
        "/TR", f'"{worker}" --run-scheduled',
    ])
    if result.returncode != 0:
        raise RuntimeError(_message(result) or "could not install the scheduled task")
    _remember_interval(minutes)


def configured_interval() -> int:
    """The interval the panel last chose, falling back to the default."""
    try:
        saved = state.get("worker_interval", config.WORKER_INTERVAL_MINUTES)
    except Exception:  # noqa: BLE001 - an unreadable state file must not break install
        saved = config.WORKER_INTERVAL_MINUTES
    return worker_schedule.normalise(saved)


def save_interval(minutes: int) -> int:
    """Persist the chosen interval without reinstalling; returns the normalised value."""
    value = worker_schedule.normalise(minutes)
    _remember_interval(value)
    return value


def _remember_interval(minutes: int) -> None:
    try:
        state.set_value("worker_interval", minutes)
    except Exception:  # noqa: BLE001 - a failed write must not undo a working install
        pass


def remove() -> None:
    """Remove the hourly worker from whichever scheduler this host has."""
    if backend() == "systemd":
        systemd_timer.remove()
        return
    if os.name != "nt":
        raise RuntimeError("no scheduler on this host, so there is nothing to remove")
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
        return "unknown", "no scheduler on this host - run the worker from cron"
    if not status["installed"]:
        return "warn", "not installed - due assignments will not run"
    if not status["enabled"]:
        return "fail", _disabled_message()
    if status["last_run"] is None:
        return "warn", "has not run yet"
    if status["last_result"] not in (0, None):
        return "fail", f"last run failed (code {status['last_result']})"
    return "ok", f"ran {_ago(status['last_run'])}"


def _disabled_message() -> str:
    if backend() == "systemd":
        return "installed but disabled - systemctl --user enable it"
    return "installed but disabled in Task Scheduler"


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
    args = list(argv if argv is not None else sys.argv[1:])
    interval = _flag_value(args, "--interval")
    positionals = _positionals(args)
    action = (positionals or ["install"])[0].lower()
    try:
        if action == "remove":
            remove()
            print(f"Removed '{TASK_NAME}'.")
        elif action == "install":
            minutes = worker_schedule.normalise(interval) if interval else configured_interval()
            install(minutes)
            print(f"Installed '{TASK_NAME}' - {worker_schedule.label(minutes)}.")
            if backend() == "systemd":
                print("User timers only fire while you are logged in unless lingering is on.")
                print(f"To keep it running after logout:  loginctl enable-linger {_user()}")
        elif action == "status":
            status = task_status()
            level, message = worker_health(status)
            print(f"'{TASK_NAME}': {message}")
            if status and status.get("interval_minutes"):
                print(f"Interval: {worker_schedule.label(status['interval_minutes'])}")
            if status and status["next_run"]:
                print(f"Next run: {status['next_run']}")
            return 0 if level == "ok" else 1
        else:
            print("usage: scheduler.py [install|remove|status] [--interval MINUTES]")
            return 2
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


def _flag_value(args: list[str], flag: str) -> str | None:
    """Read ``--flag value`` or ``--flag=value`` from an argument list."""
    for index, arg in enumerate(args):
        if arg == flag and index + 1 < len(args):
            return args[index + 1]
        if arg.startswith(flag + "="):
            return arg.split("=", 1)[1]
    return None


def _positionals(args: list[str]) -> list[str]:
    """Everything that is not a flag or a flag's value."""
    out: list[str] = []
    skip = False
    for arg in args:
        if skip:
            skip = False
            continue
        if arg == "--interval":
            skip = True
            continue
        if arg.startswith("--"):
            continue
        out.append(arg)
    return out


def _flag_value(args: list[str], flag: str) -> str | None:
    """Read ``--flag value`` or ``--flag=value`` from an argument list."""
    for index, arg in enumerate(args):
        if arg == flag and index + 1 < len(args):
            return args[index + 1]
        if arg.startswith(flag + "="):
            return arg.split("=", 1)[1]
    return None


def _user() -> str:
    return os.environ.get("USER") or os.environ.get("USERNAME") or "$USER"


if __name__ == "__main__":
    raise SystemExit(main())
