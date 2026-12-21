"""A read-only self-check that proves the worker is actually going to fire.

Every check here exists because that specific thing has failed silently before: a task that is
registered but disabled, a timer that dies at logout, a unit left on the old hourly schedule
after the interval was changed, credentials that no longer log in. Nothing in this module
changes state - no deck is created, no trunk is touched, no job is claimed.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

import assignments
import config
import scheduler
import session_lock
import worker_schedule

OK = "ok"
WARN = "warn"
FAIL = "fail"
INFO = "info"


@dataclass(frozen=True)
class Check:
    """One line of the self-check: a name, a level and a sentence explaining it."""

    name: str
    level: str
    detail: str


def run(portal_factory=None) -> list[Check]:
    """Every check, in the order a human reads them: scheduler, schedule, queue, portal."""
    status = scheduler.task_status()
    checks = _scheduler_checks(status)
    checks.extend(_schedule_checks(status))
    checks.append(_session_check())
    checks.extend(_queue_checks())
    checks.extend(_portal_checks(portal_factory))
    checks.append(_portal_health_check())
    return checks


def _session_check() -> Check:
    """Windows ties the worker to a live TUI/tray; a headless Linux host runs unattended."""
    if not session_lock.required():
        return Check("Session", OK, "not required on this host - the worker runs unattended")
    try:
        active = session_lock.is_held(config.SESSION_LOCK)
    except Exception:  # noqa: BLE001 - a lock probe must not crash the self-check
        active = False
    if active:
        return Check("Session", OK, "the TUI/tray is alive")
    return Check("Session", WARN,
                 "no TUI/tray is running - scheduled assignment runs will be skipped")


def failures(checks: list[Check]) -> list[Check]:
    return [check for check in checks if check.level == FAIL]


def exit_code(checks: list[Check]) -> int:
    """Zero only when nothing failed; a warning still runs, a failure does not."""
    return 1 if failures(checks) else 0


# ---- scheduler -----------------------------------------------------------

def _scheduler_checks(status: dict | None) -> list[Check]:
    backend = scheduler.backend()
    if backend == "unsupported":
        return [Check("Scheduler", FAIL,
                      "no scheduler on this host - use cron or install systemd")]
    checks = [Check("Scheduler", OK, _backend_detail(backend))]
    if backend == "windows":
        launcher = scheduler.ROOT / "run.bat"
        checks.append(Check(
            "Launcher", OK if launcher.is_file() else FAIL,
            f"found {launcher}" if launcher.is_file()
            else f"missing {launcher} - restore it or reinstall the worker"))
    if status is None:
        checks.append(Check("Installed", WARN, "the scheduler did not answer"))
        return checks
    checks.append(_installed_check(status))
    checks.append(_enabled_check(status))
    checks.append(_logout_check(status))
    return checks


def _backend_detail(backend: str) -> str:
    return {
        "windows": "Windows Task Scheduler (schtasks)",
        "systemd": "systemd user service (continuous worker)",
    }.get(backend, backend)


def _installed_check(status: dict) -> Check:
    if status["installed"]:
        return Check("Installed", OK, "the worker is registered")
    return Check("Installed", FAIL, "not installed - run install again")


def _enabled_check(status: dict) -> Check:
    if status["enabled"]:
        return Check("Enabled", OK, "the scheduler will fire it")
    return Check("Enabled", FAIL, scheduler.worker_health(status)[1])


def _logout_check(status: dict) -> Check:
    """A worker that dies when you log out is the single most common silent failure."""
    if status.get("interactive_only") is None:
        return Check("Survives Logout", INFO, "cannot tell whether it outlives your session")
    if status.get("interactive_only"):
        return Check("Survives Logout", WARN, _linger_fix())
    return Check("Survives Logout", OK, "runs without you being logged in")


def _linger_fix() -> str:
    if scheduler.backend() == "systemd":
        return "stops at logout - run loginctl enable-linger"
    return "runs only while you are logged in"


# ---- schedule ------------------------------------------------------------

def _schedule_checks(status: dict | None) -> list[Check]:
    if status is None:
        return []
    if scheduler.backend() == "systemd":
        return [_heartbeat_check()]
    checks = [_next_run_check(status)]
    interval = _configured_interval()
    reported = status.get("interval_minutes")
    if reported is None:
        checks.append(Check("Interval", INFO,
                            f"set to {worker_schedule.label(interval)}, not reported back"))
    elif worker_schedule.normalise(reported) == interval:
        checks.append(Check("Interval", OK, worker_schedule.label(interval)))
    else:
        checks.append(Check("Interval", WARN,
                            f"set to {worker_schedule.label(interval)} but the scheduler runs "
                            f"{worker_schedule.label(reported)} - reinstall to apply"))
    return checks


def _configured_interval() -> int:
    """The interval the panel intends, read through the scheduler so there is one answer."""
    try:
        return worker_schedule.normalise(scheduler.configured_interval())
    except Exception:  # noqa: BLE001 - an unreadable state file must not fail the check
        return worker_schedule.normalise(config.WORKER_INTERVAL_MINUTES)


def _heartbeat_check() -> Check:
    """The continuous Linux worker proves itself with the DB heartbeat, not a next-run time."""
    import health

    try:
        level, message, _age = health.worker_state()
    except Exception as exc:  # noqa: BLE001 - a broken DB is exactly what this must report
        return Check("Heartbeat", FAIL, f"cannot read the worker heartbeat: {exc}")
    mapped = {"ok": OK, "warn": WARN, "fail": FAIL}.get(level, WARN)
    return Check("Heartbeat", mapped, message)


def _next_run_check(status: dict) -> Check:
    """A next run in the past - or missing entirely - means it is not really scheduling."""
    next_run = status.get("next_run")
    if not next_run:
        return Check("Next Run", WARN, "the scheduler reports no upcoming run")
    moment = _parse_instant(next_run)
    if moment is None:
        return Check("Next Run", WARN, f"could not read the next run ({next_run})")
    now = dt.datetime.now(moment.tzinfo) if moment.tzinfo else dt.datetime.now()
    from dates import display_local

    if moment < now:
        return Check("Next Run", WARN,
                     f"{display_local(next_run)} is in the past - the scheduler is not advancing")
    return Check("Next Run", OK, display_local(next_run))


def _parse_instant(text: object) -> dt.datetime | None:
    """Parse the ISO instant either backend reports, or ``None`` when it is not one."""
    try:
        return dt.datetime.fromisoformat(str(text))
    except (TypeError, ValueError):
        return None


# ---- queue ---------------------------------------------------------------

def _queue_checks() -> list[Check]:
    try:
        rows = assignments.list_all()
    except Exception as exc:  # noqa: BLE001 - a broken DB is exactly what this must report
        return [Check("Queue", FAIL, f"cannot read the assignment queue: {exc}")]
    pending = [row for row in rows if row["status"] == assignments.PENDING]
    running = [row for row in rows if row["status"] == assignments.RUNNING]
    detail = f"{len(pending)} pending, {len(running)} running"
    level = WARN if running else OK
    if running:
        detail += " - a job is stuck; it is reclaimed after " \
                  f"{config.ASSIGN_STALE_MINUTES}m"
    return [Check("Queue", level, detail)]


# ---- portal --------------------------------------------------------------

def _portal_checks(portal_factory) -> list[Check]:
    """Log in for real: a worker that cannot authenticate assigns nothing, ever."""
    if portal_factory is None:
        try:
            import config as cfg

            cfg.require_credentials()
        except Exception as exc:  # noqa: BLE001
            return [Check("Credentials", FAIL, str(exc))]
        from portal import Portal

        portal_factory = Portal
    try:
        with portal_factory():
            # Portal.__enter__ performs the login. Calling login() again here sent a second
            # authentication request for every self-check.
            pass
    except Exception as exc:  # noqa: BLE001 - report, never crash the self-check
        return [Check("Portal Login", FAIL, _short(exc))]
    return [Check("Portal Login", OK, "signed in to the switch")]


def _short(exc: Exception) -> str:
    text = " ".join(str(exc).split())
    return text if len(text) <= 90 else text[:87].rstrip() + "..."


def _portal_health_check() -> Check:
    """Show the persisted portal API canary state; broken is a failure, degraded a warning."""
    try:
        import portal_health
        state = portal_health.summary()
    except Exception as exc:  # noqa: BLE001 - an unreadable state must not crash the check
        return Check("Portal API", INFO, f"health state unavailable: {exc}")
    status = str(state.get("status") or "unknown")
    level = {"ok": OK, "degraded": WARN, "broken": FAIL}.get(status, INFO)
    detail = str(state.get("label") or status)
    failing = state.get("failing") or []
    if failing:
        first = failing[0]
        target = (" ".join(str(part) for part in (first.get("method"), first.get("endpoint"))
                           if part) or first.get("name"))
        detail += f" - {target}: {first.get('kind_label') or first.get('detail')}"
    elif state.get("last_checked_at"):
        detail += f" (last checked {state.get('last_checked_at')})"
    return Check("Portal API", level, detail)
