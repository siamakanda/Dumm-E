"""The hourly worker as a systemd *user* timer, for Linux hosts.

Kept apart from ``scheduler.py`` (which owns the Windows Task Scheduler path) so each backend
is small enough to read and to test on its own. Nothing here touches the portal.

A user timer is the right unit for this job on a server: it runs as the deploying user, so it
sees the same ``.env``, the same ``data/dumm_e.db`` and the same ``inbox/`` as an interactive
run - no root, no separate service account to keep in sync.

The one systemd trap worth knowing: a user timer only fires while that user has a session
unless lingering is enabled. ``loginctl enable-linger`` is therefore part of the health check,
not an afterthought - a timer that never runs must never look healthy.
"""
from __future__ import annotations

import datetime as dt
import os
import shutil
import subprocess
import sys
from pathlib import Path

UNIT_NAME = "dumm-e-assignments"
SERVICE_FILE = f"{UNIT_NAME}.service"
TIMER_FILE = f"{UNIT_NAME}.timer"
DESCRIPTION = "Dumm-E CLI - assign due rate decks"


def unit_dir() -> Path:
    """Where a *user* unit lives; honours ``XDG_CONFIG_HOME`` when the host sets it."""
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "systemd" / "user"


def available() -> bool:
    """True when this really is a Linux box with a usable ``systemctl``."""
    return os.name != "nt" and shutil.which("systemctl") is not None


def _user_bus_error() -> str | None:
    """A human message when ``systemctl --user`` cannot reach the user D-Bus."""
    try:
        result = subprocess.run(
            ["systemctl", "--user", "show-environment"],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"cannot reach the systemd user session: {exc}"
    if result.returncode == 0:
        return None
    detail = (result.stderr or result.stdout or "").strip()
    return (
        "cannot reach the systemd user session "
        f"({detail or 'systemctl --user failed'}); run this from your own login session "
        "(set XDG_RUNTIME_DIR / DBUS_SESSION_BUS_ADDRESS, or use loginctl enable-linger)"
    )


def python_exe(root: Path | None = None) -> str:
    """The interpreter the worker should run under: the project venv if there is one."""
    if root is not None:
        project_venv = Path(root) / ".venv" / "bin" / "python"
        if project_venv.exists():
            return str(project_venv)
    sibling = Path(sys.executable).parent / "python"
    return str(sibling if sibling.exists() else Path(sys.executable))


def _quote(value: object) -> str:
    """Quote a systemd path only when it contains whitespace or a quote."""
    text = str(value)
    if any(char.isspace() for char in text) or '"' in text:
        return '"' + text.replace('"', '\\"') + '"'
    return text


def service_unit(root: Path) -> str:
    """The one-shot unit: run the worker once, then exit. The timer drives the schedule."""
    log = Path(root) / "logs" / "scheduler.log"
    return "\n".join([
        "[Unit]",
        f"Description={DESCRIPTION}",
        "",
        "[Service]",
        "Type=oneshot",
        f"WorkingDirectory={_quote(root)}",
        f"ExecStart={_quote(python_exe(root))} {_quote(Path(root) / 'dumm_e.py')} --run-scheduled",
        f"StandardOutput=append:{_quote(log)}",
        f"StandardError=append:{_quote(log)}",
        "",
    ])


def timer_unit(on_calendar: str = "hourly") -> str:
    """The schedule. ``Persistent=true`` catches up a run missed while the host was down."""
    return "\n".join([
        "[Unit]",
        f"Description={DESCRIPTION}",
        "",
        "[Timer]",
        f"OnCalendar={on_calendar}",
        "Persistent=true",
        "",
        "[Install]",
        "WantedBy=timers.target",
        "",
    ])


def install(root: Path, *, on_calendar: str = "hourly") -> list[Path]:
    """Write both units, reload systemd, and enable+start the timer. Returns what it wrote."""
    if not available():
        raise RuntimeError("systemd is not available on this host")
    bus_error = _user_bus_error()
    if bus_error:
        raise RuntimeError(bus_error)
    (Path(root) / "logs").mkdir(parents=True, exist_ok=True)
    target = unit_dir()
    target.mkdir(parents=True, exist_ok=True)
    service = target / SERVICE_FILE
    timer = target / TIMER_FILE
    service.write_text(service_unit(root), encoding="utf-8")
    timer.write_text(timer_unit(on_calendar), encoding="utf-8")

    _systemctl("daemon-reload")
    _systemctl("enable", "--now", TIMER_FILE)
    return [service, timer]


def remove() -> None:
    """Stop and disable the timer, then delete both unit files."""
    if not available():
        raise RuntimeError("systemd is not available on this host")
    # A timer that was never enabled is not an error worth stopping for.
    _systemctl("disable", "--now", TIMER_FILE, check=False)
    for path in (unit_dir() / TIMER_FILE, unit_dir() / SERVICE_FILE):
        try:
            path.unlink()
        except FileNotFoundError:
            continue
    _systemctl("daemon-reload", check=False)


def task_status() -> dict | None:
    """Install/enable state, last run, last exit code and next run, read from systemd.

    Every field degrades to ``None`` when systemd does not report it: a property that older
    systemd versions omit must not make the whole status unreadable.
    """
    if not available():
        return None
    installed = (unit_dir() / TIMER_FILE).is_file()
    bus_error = _user_bus_error()
    if bus_error:
        return {
            "installed": installed, "enabled": False, "last_run": None,
            "last_result": None, "next_run": None, "interactive_only": None,
            "interval_minutes": installed_interval(), "error": bus_error,
        }
    timer = _show(TIMER_FILE, "UnitFileState", "ActiveState", "NextElapseUSecRealtime")
    if timer is None:
        return None
    service = _show(SERVICE_FILE, "ExecMainStatus", "ExecMainExitTimestamp") or {}
    linger = _lingering()
    return {
        "installed": (unit_dir() / TIMER_FILE).is_file(),
        "enabled": timer.get("UnitFileState", "") == "enabled",
        "last_run": _epoch(service.get("ExecMainExitTimestamp")),
        "last_result": _exit_code(service.get("ExecMainStatus")),
        "next_run": _first_epoch(timer.get("NextElapseUSecRealtime")),
        # Without lingering a user timer stops when you log out - same trap as the Windows
        # interactive-only task, and it deserves the same warning. ``None`` means we could not
        # tell, which must not masquerade as "it's fine".
        "interactive_only": None if linger is None else not linger,
        "interval_minutes": installed_interval(),
    }


def installed_interval() -> int | None:
    """The interval written into the live unit file, read back from its ``OnCalendar``.

    Read from the file rather than from saved state on purpose: the question the self-check
    asks is "what will systemd actually do", not "what did the panel intend".
    """
    path = unit_dir() / TIMER_FILE
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    for line in text.splitlines():
        if line.strip().startswith("OnCalendar="):
            return _interval_from_calendar(line.partition("=")[2].strip())
    return None


def _interval_from_calendar(value: str) -> int | None:
    """Parse the three shapes ``worker_schedule.on_calendar`` emits, and nothing else.

    Reverse-parsing arbitrary systemd calendar syntax would be a trap; we only ever read back
    the unit this app wrote, so recognising exactly its three forms is enough.
    """
    text = value.strip()
    if text == "hourly":
        return 60
    if text.startswith("*-*-* *:"):
        return _step(text, default_unit=1)
    if text.startswith("*-*-* 00/"):
        hours = _step(text, default_unit=60)
        return hours
    return None


def _step(value: str, *, default_unit: int) -> int | None:
    """The ``N`` in ``.../N:...`` multiplied by the unit; ``None`` when it is not a number."""
    if "/" not in value:
        return None
    step = value.split("/", 1)[1].split(":", 1)[0].strip()
    return int(step) * default_unit if step.isdigit() else None


def _systemctl(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    result = subprocess.run(["systemctl", "--user", *args],
                            capture_output=True, text=True, timeout=60)
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(detail or f"systemctl {' '.join(args)} failed")
    return result


def _show(unit: str, *properties: str) -> dict[str, str] | None:
    """``systemctl show`` for ``unit``, as a dict; ``None`` when systemd cannot answer.

    ``--timestamp=unix`` keeps timestamps as epoch seconds: the default rendering is
    locale- and timezone-dependent, which would be a nightmare to parse back.
    """
    try:
        result = subprocess.run(
            ["systemctl", "--user", "--timestamp=unix", "show", unit, "-p", ",".join(properties)],
            capture_output=True, text=True, timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    fields: dict[str, str] = {}
    for line in (result.stdout or "").splitlines():
        key, sep, value = line.partition("=")
        if sep:
            fields[key.strip()] = value.strip()
    return fields


def _lingering() -> bool | None:
    """Whether this user's session survives logout; ``None`` when we cannot tell."""
    try:
        result = subprocess.run(
            ["loginctl", "show-user", os.environ.get("USER") or _whoami(), "-p", "Linger"],
            capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    value = (result.stdout or "").strip().partition("=")[2].lower()
    if value in ("yes", "true"):
        return True
    if value in ("no", "false"):
        return False
    return None


def _whoami() -> str:
    import getpass

    try:
        return getpass.getuser()
    except Exception:  # pragma: no cover - no passwd entry
        return ""


def _first_epoch(realtime: str | None, *_ignored: str | None) -> str | None:
    """The next run from systemd's wall-clock property.

    ``NextElapseUSecMonotonic`` is microseconds since boot, not an epoch, so it is deliberately
    ignored: treating it as a timestamp produced a 1970 date when realtime was absent.
    """
    return _epoch(realtime)


def _epoch(value: str | None) -> str | None:
    """``@1765224000`` / ``@1765224000123456`` -> ISO-8601 UTC, or ``None``.

    systemd reports microseconds rather than seconds for most timestamp properties, so a
    too-large number is treated as microseconds instead of silently landing in year 58000.
    """
    if not value:
        return None
    text = value.strip().lstrip("@")
    if not text or text.lower() in ("n/a", "0"):
        return None
    try:
        number = float(text)
    except ValueError:
        return None
    if number <= 0:
        return None
    if number > 1e11:
        number /= 1_000_000
    try:
        return dt.datetime.fromtimestamp(number, dt.timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def _exit_code(value: str | None) -> int | None:
    """``0`` is success; an empty property means the service has not run yet."""
    if value is None:
        return None
    text = str(value).strip()
    return int(text) if text.lstrip("-").isdigit() else None
