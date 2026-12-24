"""CLI status and worker checks: ``--status``, ``--timing-report``, worker self-check and install.

Moved out of ``dumm_e.py``; only reads local state and never touches the switch.
"""
from __future__ import annotations

import json

import config
import scheduler
import worker_check
from ui import console


def _timing_report() -> int:
    import timing

    rows = timing.summarize()
    if not rows:
        print(f"no timing records in {config.TIMING_LOG} yet")
        return 0
    print(f"{'SCOPE':10s} {'OPERATION':34s} {'COUNT':>7s} {'AVG_MS':>9s} "
          f"{'P95_MS':>9s} {'MAX_MS':>9s} {'TOTAL_MS':>11s}")
    for row in rows:
        print(f"{row['scope'][:10]:10s} {row['name'][:34]:34s} {row['count']:7d} "
              f"{row['avg_ms']:9.2f} {row['p95_ms']:9.2f} {row['max_ms']:9.2f} "
              f"{row['total_ms']:11.2f}")
    return 0


def _install_scheduler() -> int:
    scheduler.install()
    console.ok("installed the continuous systemd worker service")
    return 0


def _portal_health_payload() -> dict:
    """Persisted portal API health for ``--status``; never raises."""
    try:
        import portal_health
        return portal_health.summary()
    except Exception as exc:  # noqa: BLE001 - a probe must never traceback
        return {
            "status": "unknown", "level": "info",
            "label": f"Portal API health unavailable: {exc}",
            "checks": [], "failing": [], "last_checked_at": None,
            "last_success_at": None, "first_failure_at": None,
            "blocked": False, "enabled": False,
        }


def _status(*, as_json: bool = False) -> int:
    """A worker probe for scripts and SSH, without the panel or a login.

    ``--json`` emits one machine-readable object for monitoring; the exit code is unchanged
    (0 only when the worker is healthy).
    """
    try:
        status = scheduler.task_status()
    except Exception as exc:  # noqa: BLE001 - a probe must never traceback
        if as_json:
            print(json.dumps({"level": "fail", "message": f"status check failed: {exc}"},
                             ensure_ascii=False))
        else:
            console.fail(f"status check failed: {console.reason(exc)}")
        return 1
    level, message = scheduler.worker_health(status)
    portal_state = _portal_health_payload()
    portal_broken = (bool(portal_state.get("enabled", True))
                     and portal_state.get("status") == "broken")
    healthy = level == "ok" and not portal_broken

    if as_json:
        print(json.dumps(_status_payload(level, message, status,
                                         portal_state=portal_state),
                         ensure_ascii=False))
        return 0 if healthy else 1

    console.line(f"Worker: {message}")
    console.line(f"Portal API: {portal_state.get('label')}")
    failing = portal_state.get("failing") or []
    if failing:
        first = failing[0]
        target = (" ".join(part for part in (first.get("method"), first.get("endpoint"))
                           if part) or first.get("name"))
        console.line(f"  {target}: {first.get('kind_label') or first.get('detail')}")
    return 0 if healthy else 1


def _status_payload(level: str, message: str, status: dict | None, *,
                    portal_state: dict | None = None) -> dict:
    """The JSON shape of ``--status``: stable keys plus the raw timestamps."""
    payload: dict = {"level": level, "message": message}
    if status:
        for key in ("installed", "enabled", "last_run", "last_result", "interactive_only"):
            if key in status:
                payload[key] = status[key]
    if portal_state is not None:
        payload["portal_api"] = portal_state
    return payload


def _test_worker() -> int:
    """The read-only self-check: prove the worker will fire, without touching the switch."""
    checks = []
    try:
        checks = worker_check.run()
    except Exception as exc:  # noqa: BLE001 - a broken check must report, not crash the panel
        console.fail(f"self-check could not run: {exc}")
        return 1

    console.section("Worker Self-Check")
    width = max(len(check.name) for check in checks) + 2
    rows = [_check_row(check, width) for check in checks]
    console.panel("Checks", rows)
    failed = worker_check.failures(checks)
    if failed:
        console.blank()
        console.fail(f"{len(failed)} check(s) failed - the worker will not run correctly")
        return 1
    console.blank()
    console.ok("the worker is wired correctly")
    return 0


def _check_row(check, width: int) -> str:
    """Name on the left, verdict in colour, badge pinned right - never let them collide."""
    head = f"{console.dim(check.name.ljust(width))}{_check_value(check)}"
    return console.split_content(head, _check_badge(check.level))


def _check_value(check) -> str:
    paint = {"ok": console.green, "warn": console.yellow,
             "fail": console.red}.get(check.level, console.dim)
    return paint(check.detail)


def _check_badge(level: str) -> str:
    text = {"ok": "OK", "warn": "WARN", "fail": "FAIL"}.get(level, "INFO")
    return console.badge(text, level)


def _remove_scheduler() -> int:
    scheduler.remove()
    console.ok("removed the worker")
    return 0

