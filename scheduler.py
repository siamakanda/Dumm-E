"""Install/remove the assignment worker, on either platform (no third-party imports).

Two backends behind one interface, so the control panel and the CLI never branch on OS:

    Windows  ``schtasks``            -> ``run-hidden.vbs`` -> ``run.bat --run-scheduled``
    Linux    systemd user service    -> continuous ``dumm_e.py --worker`` (see ``systemd_timer.py``)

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
    last_text = fields.get("Last Run Time", "")
    next_text = fields.get("Next Run Time", "")
    last_run = _timestamp(last_text)
    next_run = _timestamp(next_text)
    return {
        "installed": True,
        "enabled": state_text == "enabled",
        "last_run": last_run,
        "last_result": _result_code(code),
        "next_run": next_run,
        "interactive_only": "interactive" in fields.get("Logon Mode", "").lower(),
        "interval_minutes": _schtasks_interval(fields),
        # schtasks prints dates in the Windows regional format. We only parse the US/English
        # one; a non-empty value that did not parse is a locale problem, not "never ran".
        "locale_error": bool(_real_timestamp_text(last_text) and last_run is None
                             or _real_timestamp_text(next_text) and next_run is None),
    }


def _real_timestamp_text(value: str) -> bool:
    """True when schtasks printed a timestamp rather than ``N/A``."""
    text = " ".join(str(value or "").split())
    return bool(text) and not text.lower().startswith("n/a")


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


def _result_code(value: str) -> int | None:
    """Parse ``Last Result`` whether schtasks prints decimal or ``0x...``."""
    text = str(value or "").strip()
    if not text:
        return None
    if text.lower().startswith("0x"):
        try:
            return int(text, 16)
        except ValueError:
            return None
    return int(text) if text.lstrip("-").isdigit() else None


def _timestamp(value: str) -> str | None:
    """``12/8/2026 12:00:01 AM`` -> ISO, or ``None`` for "N/A" / a non-US locale format.

    ``schtasks /FO LIST`` is localised, including its date format. This parses the English/US
    format that the worker documents as a requirement; anything else is reported as a locale
    problem by ``task_status`` rather than silently looking like "never ran".
    """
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
        systemd_timer.install(ROOT)
        _remember_interval(minutes)
        return
    if os.name != "nt":
        raise RuntimeError(
            "no scheduler on this host: install systemd, or add a crontab entry running "
            "`python dumm_e.py --run-scheduled`"
        )
    worker_path = ROOT / "run.bat"
    if not worker_path.is_file():
        raise RuntimeError(f"{worker_path} is missing - restore the launcher, then install again")
    # Point the task at the windowless launcher, not run.bat: an interactive-logon task
    # that runs a batch file flashes a cmd.exe window on every tick. wscript.exe has no
    # console, and run-hidden.vbs hides the cmd.exe it starts.
    launcher = ROOT / "run-hidden.vbs"
    if not launcher.is_file():
        raise RuntimeError(f"{launcher} is missing - restore the windowless launcher, then install again")
    result = _run([
        "schtasks", "/Create", "/F", "/TN", TASK_NAME,
        *worker_schedule.schtasks_args(minutes),
        "/ST", "00:00",
        "/TR", f'wscript.exe "{launcher}"',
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
    """Remove the worker from whichever scheduler this host has."""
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
    if status.get("error"):
        return "fail", status["error"]
    if not status["installed"]:
        return "warn", "not installed - due assignments will not run"
    if not status["enabled"]:
        return "fail", _disabled_message()
    if status.get("locale_error"):
        return "warn", ("could not read the scheduler's timestamp - set Windows regional "
                        "format to English (United States)")
    if status["last_run"] is None:
        return "warn", "has not run yet"
    if status["last_result"] == 267009:          # 0x41301: the task is running right now
        return "ok", "still running"
    if status["last_result"] not in (0, None):
        return "fail", f"last run failed ({_result_message(status['last_result'], status)})"
    return "ok", f"ran {_ago(status['last_run'])}"


# Task Scheduler reports a run's outcome as an HRESULT. Printing the raw signed integer (-2147020576)
# tells a human nothing, so the ones we actually see are spelled out.
_RESULT_MEANINGS = {
    267009: "still running",                       # 0x41301
    267011: "has not run yet",                     # 0x41303
    267014: "was stopped before it finished",      # 0x41306
    -2147020576: "was refused by Task Scheduler",  # 0x800710E0
    -2147024894: "could not find the command",     # 0x80070002 - run.bat moved or deleted
    -2147024891: "was denied access",              # 0x80070005
}


def _result_message(code: int, status: dict | None = None) -> str:
    """A readable sentence for a Task Scheduler result code, plus the likely cause.

    The refusal code is the one that matters in practice: an interactive-only task refuses to
    start when nobody is logged in, which looks like a silent failure in the log.
    """
    meaning = _RESULT_MEANINGS.get(code)
    if meaning is None:
        return f"code {code}"
    if code == -2147020576 and (status or {}).get("interactive_only"):
        return f"{meaning} - it only runs while you are logged in"
    if code == -2147024894:
        return f"{meaning} - run.bat is missing; reinstall the worker"
    return meaning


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
            if backend() == "systemd":
                print(f"Installed '{TASK_NAME}' - continuous worker.")
                print("A user service stops at logout unless lingering is on.")
                print(f"To keep it running after logout:  loginctl enable-linger {_user()}")
            else:
                print(f"Installed '{TASK_NAME}' - {worker_schedule.label(minutes)}.")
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


def _user() -> str:
    return os.environ.get("USER") or os.environ.get("USERNAME") or "$USER"


if __name__ == "__main__":
    raise SystemExit(main())
