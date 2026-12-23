"""A read-only self-check that proves the Linux worker is actually going to fire.

Every check exists because that specific thing has failed silently before: a unit that is not
installed or enabled, a user service that dies at logout, a stale heartbeat, credentials that
no longer log in. Nothing here changes state - no deck is created, no trunk is touched, no job
is claimed.
"""
from __future__ import annotations

from dataclasses import dataclass

import assignments
import config
import scheduler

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
    """Every check, in the order a human reads them: scheduler, heartbeat, queue, portal."""
    status = scheduler.task_status()
    checks = _scheduler_checks(status)
    checks.append(_heartbeat_check())
    checks.extend(_queue_checks())
    checks.extend(_portal_checks(portal_factory))
    checks.append(_portal_health_check())
    return checks


def failures(checks: list[Check]) -> list[Check]:
    return [check for check in checks if check.level == FAIL]


def exit_code(checks: list[Check]) -> int:
    """Zero only when nothing failed; a warning still runs, a failure does not."""
    return 1 if failures(checks) else 0


# ---- scheduler -----------------------------------------------------------

def _scheduler_checks(status: dict | None) -> list[Check]:
    if scheduler.backend() != "systemd":
        return [Check("Scheduler", FAIL,
                      "no systemd on this host - install systemd to supervise the worker")]
    checks = [Check("Scheduler", OK, "systemd service (continuous worker)")]
    if status is None:
        checks.append(Check("Installed", WARN, "systemd did not answer"))
        return checks
    checks.append(_installed_check(status))
    checks.append(_enabled_check(status))
    checks.append(_logout_check(status))
    return checks


def _installed_check(status: dict) -> Check:
    if status["installed"]:
        return Check("Installed", OK, "the worker unit is installed")
    return Check("Installed", FAIL, "not installed - run install.sh or --install-scheduler")


def _enabled_check(status: dict) -> Check:
    if status["enabled"]:
        return Check("Enabled", OK, "the service is enabled")
    return Check("Enabled", FAIL, scheduler.worker_health(status)[1])


def _logout_check(status: dict) -> Check:
    """A user service that dies when you log out is the most common silent failure."""
    if status.get("interactive_only") is None:
        return Check("Survives Logout", INFO, "cannot tell whether it outlives your session")
    if status.get("interactive_only"):
        return Check("Survives Logout", WARN,
                     "stops at logout - run loginctl enable-linger $USER")
    return Check("Survives Logout", OK, "runs without you being logged in")


# ---- heartbeat -----------------------------------------------------------

def _heartbeat_check() -> Check:
    """The continuous worker proves itself with the DB heartbeat, not a next-run time."""
    import health

    try:
        level, message, _age = health.worker_state()
    except Exception as exc:  # noqa: BLE001 - a broken DB is exactly what this must report
        return Check("Heartbeat", FAIL, f"cannot read the worker heartbeat: {exc}")
    mapped = {"ok": OK, "warn": WARN, "fail": FAIL}.get(level, WARN)
    return Check("Heartbeat", mapped, message)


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
