"""The dashboard worker as a systemd *user* service, for Linux hosts.

Replaces the hourly one-shot timer: the worker now runs continuously (``dumm_e.py --worker``)
with a heartbeat in the database, so the dashboard can show progress immediately.

A user service (not a system unit) sees the same ``.env``, ``data/dumm_e.db`` and ``inbox/`` as
an interactive run. The systemd trap is the same as before: without ``loginctl enable-linger`` a
user service stops at logout, so lingering is part of the health output.
"""
from __future__ import annotations

import datetime as dt
import os
import shutil
import subprocess
import sys
from pathlib import Path

UNIT_NAME = "dumm-e-worker"
SERVICE_FILE = f"{UNIT_NAME}.service"
LEGACY_SERVICE_FILE = "dumm-e-assignments.service"
LEGACY_TIMER_FILE = "dumm-e-assignments.timer"
DESCRIPTION = "Dumm-E dashboard worker (continuous)"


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
    """The long-running worker unit: tick until stopped, restart on failure."""
    log = Path(root) / "logs" / "worker.log"
    return "\n".join([
        "[Unit]",
        f"Description={DESCRIPTION}",
        "",
        "[Service]",
        "Type=simple",
        f"WorkingDirectory={_quote(root)}",
        f"ExecStart={_quote(python_exe(root))} {_quote(Path(root) / 'dumm_e.py')} --worker",
        "Restart=on-failure",
        "RestartSec=5",
        f"StandardOutput=append:{_quote(log)}",
        f"StandardError=append:{_quote(log)}",
        "",
        "[Install]",
        "WantedBy=default.target",
        "",
    ])


def install(root: Path) -> list[Path]:
    """Write and enable the continuous worker service; remove the legacy hourly timer."""
    if not available():
        raise RuntimeError("systemd is not available on this host")
    bus_error = _user_bus_error()
    if bus_error:
        raise RuntimeError(bus_error)
    (Path(root) / "logs").mkdir(parents=True, exist_ok=True)
    target = unit_dir()
    target.mkdir(parents=True, exist_ok=True)
    _remove_legacy(target)
    service = target / SERVICE_FILE
    service.write_text(service_unit(root), encoding="utf-8")
    _systemctl("daemon-reload")
    _systemctl("enable", "--now", SERVICE_FILE)
    return [service]


def _remove_legacy(target: Path) -> None:
    """Retire the old one-shot service + timer if this host had them installed."""
    _systemctl("disable", "--now", LEGACY_TIMER_FILE, check=False)
    _systemctl("disable", "--now", LEGACY_SERVICE_FILE, check=False)
    for name in (LEGACY_TIMER_FILE, LEGACY_SERVICE_FILE):
        try:
            (target / name).unlink()
        except FileNotFoundError:
            continue


def remove() -> None:
    """Stop and disable the service, then delete its unit (and any legacy timer units)."""
    if not available():
        raise RuntimeError("systemd is not available on this host")
    _systemctl("disable", "--now", SERVICE_FILE, check=False)
    _systemctl("disable", "--now", LEGACY_TIMER_FILE, check=False)
    _systemctl("disable", "--now", LEGACY_SERVICE_FILE, check=False)
    for name in (SERVICE_FILE, LEGACY_TIMER_FILE, LEGACY_SERVICE_FILE):
        try:
            (unit_dir() / name).unlink()
        except FileNotFoundError:
            continue
    _systemctl("daemon-reload", check=False)


def _status_from_service(service: dict[str, str], *, installed: bool,
                         linger: bool | None) -> dict:
    """Normalise ``systemctl show`` fields into the shared status shape."""
    active_state = service.get("ActiveState", "")
    sub_state = service.get("SubState", "")
    if active_state == "active" and sub_state == "running":
        # Same sentinel worker_health uses for "still running" on Windows Task Scheduler.
        last_result = 267009
    elif active_state == "failed":
        last_result = _exit_code(service.get("ExecMainStatus")) or 1
    else:
        last_result = _exit_code(service.get("ExecMainStatus"))
    return {
        "installed": installed,
        "enabled": service.get("UnitFileState", "") == "enabled",
        "last_run": _epoch(service.get("ExecMainStartTimestamp")),
        "last_result": last_result,
        "next_run": None,
        "interactive_only": None if linger is None else not linger,
        "interval_minutes": None,
    }


def task_status() -> dict | None:
    """Install/enable/active state and last start/exit, read from systemd.

    Production VPS deployments use hardened system units under
    ``/etc/systemd/system/dumm-e-worker.service`` (see ``deploy/``), while local installs use a
    systemd *user* unit. Read the user unit when present, then fall back to a loaded system unit.
    """
    if not available():
        return None
    user_unit = (unit_dir() / SERVICE_FILE).is_file()
    bus_error = _user_bus_error()
    if bus_error:
        return {
            "installed": user_unit, "enabled": False, "last_run": None,
            "last_result": None, "next_run": None, "interactive_only": None,
            "interval_minutes": None, "error": bus_error,
        }
    if not user_unit:
        system_service = _show_system(
            SERVICE_FILE, "LoadState", "UnitFileState", "ActiveState", "SubState",
            "ExecMainStatus", "ExecMainStartTimestamp")
        if system_service and system_service.get("LoadState") == "loaded":
            # A system unit runs independently of a login session, so linger does not apply.
            return _status_from_service(system_service, installed=True, linger=True)
    service = _show(SERVICE_FILE, "UnitFileState", "ActiveState", "SubState",
                    "ExecMainStatus", "ExecMainStartTimestamp")
    if service is None:
        return None
    return _status_from_service(service, installed=user_unit, linger=_lingering())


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


def _show_system(unit: str, *properties: str) -> dict[str, str] | None:
    """``systemctl show`` for a system-wide unit (used by the production VPS deployment)."""
    try:
        result = subprocess.run(
            ["systemctl", "--timestamp=unix", "show", unit, "-p", ",".join(properties)],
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
