"""Portal API contract health: scheduled canary, endpoint state, alerts and fail-safe gate.

The continuous worker runs a read-only probe on startup and on an interval. Results are stored
per check in ``portal_health``; overall state transitions (ok/degraded/broken) drive alerts and
whether mutating worker operations are paused. The web process only reads the stored state.
"""
from __future__ import annotations

import datetime as dt
import re
import sqlite3
from contextlib import contextmanager

import requests

import config
import db
import notify
import portal_contract
from portal import PortalContractError, classify_exception, is_definitive_kind, kind_label

OK = "ok"
DEGRADED = "degraded"
BROKEN = "broken"
UNKNOWN = "unknown"

_STATUS_LEVEL = {OK: "ok", DEGRADED: "warn", BROKEN: "fail", UNKNOWN: "info"}
_STATUS_LABEL = {
    OK: "Portal API OK",
    DEGRADED: "Portal API degraded",
    BROKEN: "Portal API broken",
    UNKNOWN: "Portal API not checked yet",
}
_SETTING_OVERALL = "portal_health_status"
_SETTING_LAST_ALERT_AT = "portal_health_last_alert_at"
_SETTING_LAST_ALERT_STATUS = "portal_health_last_alert_status"
_SETTING_LAST_URGENT_AT = "portal_health_last_urgent_at"
_SETTING_LAST_SEEN_STATUS = "portal_health_last_seen_status"
_PRECHECK_PREFIX = "portal_precheck:"
_OPERATION_PREFIX = "operation:"
_NUMERIC_SEGMENT = re.compile(r"(?<=/)\d+(?=/|$)")


@contextmanager
def _conn(conn: sqlite3.Connection | None):
    owned = conn is None
    active = conn or db.connect()
    try:
        yield active
    finally:
        if owned:
            active.close()


def _parse(value) -> dt.datetime | None:
    if not value:
        return None
    try:
        return dt.datetime.strptime(str(value), config.UTC_FORMAT).replace(
            tzinfo=dt.timezone.utc)
    except (TypeError, ValueError):
        return None


def _now(stamp: str | None = None) -> str:
    return stamp or db.now_utc()


def _get_setting(active: sqlite3.Connection, key: str) -> str | None:
    row = active.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return str(row[0]) if row and row[0] is not None else None


def _set_setting(active: sqlite3.Connection, key: str, value: str) -> None:
    active.execute(
        "INSERT INTO settings(key, value) VALUES(?, ?)"
        " ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))


def current_status(conn: sqlite3.Connection | None = None) -> str:
    with _conn(conn) as active:
        try:
            return _get_setting(active, _SETTING_OVERALL) or UNKNOWN
        except sqlite3.OperationalError:
            return UNKNOWN


def blocks_mutations(status: str | None = None,
                     conn: sqlite3.Connection | None = None) -> bool:
    """True while the worker should pause mutating portal operations (broken contract)."""
    if not config.PORTAL_HEALTH_ENABLED:
        return False
    state = current_status(conn) if status is None else str(status)
    return bool(config.PORTAL_HEALTH_PAUSE_ON_BROKEN) and state == BROKEN


# ---- scheduling ----------------------------------------------------------

def is_due(now: str | None = None, conn: sqlite3.Connection | None = None) -> bool:
    """Whether the canary interval has elapsed (or it has never run)."""
    if not config.PORTAL_HEALTH_ENABLED:
        return False
    stamp = _now(now)
    with _conn(conn) as active:
        try:
            row = active.execute("SELECT MAX(last_checked_at) FROM portal_health").fetchone()
        except sqlite3.OperationalError:
            return True
        last = row[0] if row else None
    then = _parse(last)
    current = _parse(stamp)
    if then is None or current is None:
        return True
    return (current - then).total_seconds() >= max(1, int(config.PORTAL_HEALTH_INTERVAL_SECONDS))


def precheck_due(now: str | None = None, conn: sqlite3.Connection | None = None) -> list[dict]:
    """Pending activations crossing a pre-activation window (30/10 minutes) not yet probed."""
    if not config.PORTAL_HEALTH_ENABLED:
        return []
    stamp = _now(now)
    current = _parse(stamp)
    if current is None:
        return []
    windows = sorted({int(value) for value in config.PORTAL_PRECHECK_MINUTES if int(value) > 0},
                     reverse=True)
    if not windows:
        return []
    with _conn(conn) as active:
        try:
            rows = active.execute(
                "SELECT id, job_id, deck_id, deck_name, trunk_id, trunk_name, run_at"
                " FROM assignments WHERE status='pending' ORDER BY run_at, id").fetchall()
            stored = active.execute(
                "SELECT key, value FROM settings WHERE key LIKE ?",
                (_PRECHECK_PREFIX + "%",)).fetchall()
        except sqlite3.OperationalError:
            return []
        pending_runs = {int(row["id"]): str(row["run_at"]) for row in rows}
        marked: set[str] = set()
        stale_keys: list[str] = []
        for key_row in stored:
            key = str(key_row[0])
            suffix = key[len(_PRECHECK_PREFIX):]
            try:
                assignment_id = int(suffix.split(":", 1)[0])
            except (TypeError, ValueError):
                stale_keys.append(key)
                continue
            if assignment_id not in pending_runs or str(key_row[1]) != pending_runs[assignment_id]:
                stale_keys.append(key)
            else:
                marked.add(key)
        if stale_keys:
            try:
                with active:
                    active.executemany("DELETE FROM settings WHERE key=?",
                                       [(key,) for key in stale_keys])
            except sqlite3.OperationalError:
                pass
    markers: list[dict] = []
    for row in rows:
        due = _parse(row["run_at"])
        if due is None:
            continue
        seconds = (due - current).total_seconds()
        if seconds <= 0 or seconds > windows[0] * 60:
            continue
        for window in windows:
            if seconds > window * 60:
                continue
            key = f"{_PRECHECK_PREFIX}{int(row['id'])}:{window}"
            if key in marked:
                continue
            markers.append({
                "key": key, "assignment_id": int(row["id"]), "window_minutes": window,
                "job_id": row["job_id"], "deck_id": row["deck_id"],
                "deck_name": row["deck_name"], "trunk_id": row["trunk_id"],
                "trunk_name": row["trunk_name"], "run_at": row["run_at"],
            })
    return markers


def mark_prechecks(markers: list[dict], now: str | None = None,
                   conn: sqlite3.Connection | None = None) -> int:
    if not markers:
        return 0
    stamp = _now(now)
    count = 0
    with _conn(conn) as active, active:
        for marker in markers:
            key = str(marker.get("key") or "")
            if not key:
                continue
            _set_setting(active, key, str(marker.get("run_at") or stamp))
            count += 1
    return count


# ---- persistence ---------------------------------------------------------

def _normalise_check(raw: dict) -> dict:
    ok = bool(raw.get("ok"))
    kind = None if ok else str(raw.get("kind") or "unknown")
    return {
        "name": str(raw.get("name") or "probe"),
        "ok": ok,
        "required": bool(raw.get("required", True)),
        "kind": kind,
        "detail": str(raw.get("detail") or ""),
        "method": raw.get("method"),
        "endpoint": raw.get("endpoint"),
        "status": raw.get("status"),
    }


def _public_check(row: dict) -> dict:
    status = str(row.get("status") or UNKNOWN)
    kind = row.get("kind")
    return {
        "name": str(row.get("check_name") or ""),
        "status": status,
        "level": _STATUS_LEVEL.get(status, "info"),
        "ok": status == OK,
        "required": bool(row.get("required", 1)),
        "kind": kind,
        "kind_label": kind_label(kind) if kind else "",
        "method": row.get("method"),
        "endpoint": row.get("endpoint"),
        "detail": row.get("detail") or "",
        "http_status": row.get("http_status"),
        "consecutive_failures": int(row.get("consecutive_failures") or 0),
        "first_failure_at": row.get("first_failure_at"),
        "last_failure_at": row.get("last_failure_at"),
        "last_success_at": row.get("last_success_at"),
        "last_checked_at": row.get("last_checked_at"),
    }


def _upsert_check(active: sqlite3.Connection, row: dict) -> None:
    active.execute(
        "INSERT OR REPLACE INTO portal_health"
        " (check_name, status, kind, method, endpoint, detail, http_status, required,"
        "  consecutive_failures, first_failure_at, last_failure_at, last_success_at,"
        "  last_checked_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (row["check_name"], row["status"], row["kind"], row["method"], row["endpoint"],
         row["detail"], row.get("http_status"), int(row["required"]),
         int(row["consecutive_failures"]), row["first_failure_at"],
         row["last_failure_at"], row["last_success_at"], row["last_checked_at"]))


def record_checks(checks: list[dict], *, now: str | None = None,
                  conn: sqlite3.Connection | None = None,
                  prune_missing: bool = False) -> dict:
    """Persist check results, recompute overall state, return the evaluation."""
    stamp = _now(now)
    threshold = max(1, int(config.PORTAL_HEALTH_FAILURE_THRESHOLD))
    with _conn(conn) as active, active:
        previous = _get_setting(active, _SETTING_OVERALL) or UNKNOWN
        existing = {str(row["check_name"]): dict(row)
                    for row in active.execute("SELECT * FROM portal_health").fetchall()}
        seen: set[str] = set()
        for raw in checks:
            check = _normalise_check(raw)
            name = check["name"]
            seen.add(name)
            prev = existing.get(name)
            if check["ok"]:
                row = {
                    "check_name": name, "status": OK, "kind": None,
                    "method": check["method"], "endpoint": check["endpoint"],
                    "detail": check["detail"], "http_status": None,
                    "required": check["required"],
                    "consecutive_failures": 0, "first_failure_at": None,
                    "last_failure_at": prev.get("last_failure_at") if prev else None,
                    "last_success_at": stamp, "last_checked_at": stamp,
                }
            else:
                kind = check["kind"]
                prev_count = int(prev.get("consecutive_failures") or 0) if prev else 0
                count = (prev_count + 1 if prev and prev.get("status") != OK else 1)
                first = (prev.get("first_failure_at")
                         if prev and prev.get("first_failure_at") else stamp)
                status = (BROKEN if is_definitive_kind(kind) or count >= threshold
                          else DEGRADED)
                row = {
                    "check_name": name, "status": status, "kind": kind,
                    "method": check["method"], "endpoint": check["endpoint"],
                    "detail": check["detail"], "http_status": check.get("status"),
                    "required": check["required"],
                    "consecutive_failures": count, "first_failure_at": first,
                    "last_failure_at": stamp,
                    "last_success_at": prev.get("last_success_at") if prev else None,
                    "last_checked_at": stamp,
                }
            _upsert_check(active, row)
        _expire_operation_failures(active, stamp)
        if prune_missing:
            for stale in set(existing) - seen:
                if stale.startswith(_OPERATION_PREFIX):
                    continue
                active.execute("DELETE FROM portal_health WHERE check_name=?", (stale,))
        rows = [dict(row) for row in active.execute(
            "SELECT * FROM portal_health ORDER BY check_name").fetchall()]
        required_failures = [row for row in rows
                             if int(row.get("required") or 0) and row.get("status") != OK]
        if not rows:
            overall = UNKNOWN
        elif any(row.get("status") == BROKEN for row in required_failures):
            overall = BROKEN
        elif required_failures:
            overall = DEGRADED
        else:
            overall = OK
        _set_setting(active, _SETTING_OVERALL, overall)
        public = [_public_check(row) for row in rows]
        evaluation = {
            "status": overall,
            "previous_status": previous,
            "checks": public,
            "failing": [check for check in public if check["status"] != OK],
            "checked_at": stamp,
        }
    return evaluation


# ---- probing -------------------------------------------------------------

def _expire_operation_failures(active: sqlite3.Connection, stamp: str) -> int:
    """Drop live-operation failure rows older than the configured safety TTL."""
    current = _parse(stamp)
    if current is None:
        return 0
    ttl = max(1, int(getattr(config, "PORTAL_HEALTH_OPERATION_TTL_SECONDS", 3600)))
    cutoff = (current - dt.timedelta(seconds=ttl)).strftime(config.UTC_FORMAT)
    cur = active.execute(
        "DELETE FROM portal_health WHERE check_name LIKE ? AND last_checked_at < ?",
        (_OPERATION_PREFIX + "%", cutoff))
    return int(cur.rowcount or 0)


def _synthetic_check(name: str, exc: BaseException, *, method: str | None = None,
                     endpoint: str | None = None) -> dict:
    kind = getattr(exc, "kind", None) or classify_exception(exc)
    return {
        "name": name, "ok": False, "required": True, "kind": kind,
        "detail": str(exc), "method": getattr(exc, "method", None) or method,
        "endpoint": getattr(exc, "path", None) or endpoint,
        "status": getattr(exc, "status", None),
    }


def run_probe(portal, *, now: str | None = None, conn: sqlite3.Connection | None = None,
              notify_enabled: bool = True, trunk_name: str | None = None) -> dict:
    """Run the read-only contract probe, persist results, and announce transitions."""
    stamp = _now(now)
    wanted = config.PORTAL_HEALTH_TRUNK_NAME if trunk_name is None else trunk_name
    try:
        report = portal_contract.probe(portal, trunk_name=(wanted or None))
        checks = list(report.get("checks") or [])
        if not checks:
            ok = bool(report.get("ok"))
            checks = [{
                "name": "probe", "ok": ok, "required": True,
                "kind": None if ok else "unknown",
                "detail": "probe returned no checks", "method": None, "endpoint": None,
            }]
    except Exception as exc:  # noqa: BLE001 - a probe failure must be recorded, not crash a tick
        checks = [_synthetic_check("probe", exc)]
    evaluation = record_checks(checks, now=stamp, conn=conn, prune_missing=True)
    if notify_enabled:
        evaluation = _announce(evaluation, now=stamp, conn=conn)
    else:
        evaluation.setdefault("notified", None)
    return evaluation


def record_probe_exception(exc: BaseException, *, now: str | None = None,
                           conn: sqlite3.Connection | None = None,
                           notify_enabled: bool = True) -> dict:
    """Persist a failure that happened before probing (e.g. the canary login failed)."""
    stamp = _now(now)
    check = _synthetic_check("login", exc, method="POST", endpoint="session/login")
    evaluation = record_checks([check], now=stamp, conn=conn, prune_missing=False)
    if notify_enabled:
        evaluation = _announce(evaluation, now=stamp, conn=conn)
    else:
        evaluation.setdefault("notified", None)
    return evaluation


def _normalise_endpoint(path: str | None) -> str | None:
    if not path:
        return None
    return _NUMERIC_SEGMENT.sub("{id}", str(path).lstrip("/"))


def _operation_check_name(method: str | None, path: str | None = None,
                          endpoint: str | None = None) -> str:
    normalised = _normalise_endpoint(path) if path else _normalise_endpoint(endpoint)
    return f"{_OPERATION_PREFIX}{str(method or 'CALL').upper()}:{normalised or 'unknown'}"


def note_operation_failure(exc: BaseException | None = None, *, kind: str | None = None,
                           method: str | None = None, path: str | None = None,
                           status: int | None = None, detail: str | None = None,
                           now: str | None = None, conn: sqlite3.Connection | None = None,
                           notify_enabled: bool = True) -> dict | None:
    """Record a classified contract failure from a live portal operation."""
    if not config.PORTAL_HEALTH_ENABLED:
        return None
    if exc is not None:
        kind = kind or getattr(exc, "kind", None) or classify_exception(exc)
        method = method or getattr(exc, "method", None)
        path = path or getattr(exc, "path", None)
        if status is None:
            status = getattr(exc, "status", None) or getattr(exc, "status_code", None)
        detail = detail or str(exc)
    kind = str(kind or "unknown")
    endpoint = _normalise_endpoint(path)
    name = _operation_check_name(method, endpoint=endpoint)
    check = {"name": name, "ok": False, "required": True, "kind": kind,
             "detail": str(detail or ""), "method": method, "endpoint": endpoint,
             "status": status}
    stamp = _now(now)
    evaluation = record_checks([check], now=stamp, conn=conn, prune_missing=False)
    if notify_enabled:
        evaluation = _announce(evaluation, now=stamp, conn=conn)
    else:
        evaluation.setdefault("notified", None)
    return evaluation


def clear_operation_failure(*, method: str | None = None, path: str | None = None,
                            endpoint: str | None = None, name: str | None = None,
                            now: str | None = None,
                            conn: sqlite3.Connection | None = None,
                            notify_enabled: bool = True) -> dict | None:
    """Clear a live-operation failure after the same operation succeeds.

    Canary probes deliberately leave ``operation:*`` rows alone; only a successful operation on
    that endpoint (or TTL expiry) removes them. Recomputes overall health and announces recovery
    if nothing else is failing.
    """
    if not config.PORTAL_HEALTH_ENABLED:
        return None
    check_name = name or _operation_check_name(method, path, endpoint)
    stamp = _now(now)
    with _conn(conn) as active, active:
        deleted = active.execute(
            "DELETE FROM portal_health WHERE check_name=?", (check_name,)).rowcount
    if not deleted:
        return None
    evaluation = record_checks([], now=stamp, conn=conn, prune_missing=False)
    if notify_enabled:
        evaluation = _announce(evaluation, now=stamp, conn=conn)
    else:
        evaluation.setdefault("notified", None)
    return evaluation


def is_recordable_failure(exc: BaseException | None) -> bool:
    """Whether a live exception is a portal contract or transport failure worth recording."""
    return isinstance(exc, (PortalContractError, requests.RequestException))


# ---- alerts --------------------------------------------------------------

def _work_at_risk(active: sqlite3.Connection, stamp: str) -> dict:
    current = _parse(stamp) or dt.datetime.now(dt.timezone.utc)
    urgent_hours = max(0, int(config.PORTAL_HEALTH_URGENT_HOURS))
    due_soon: list[dict] = []
    pending_count = 0
    try:
        rows = active.execute(
            "SELECT id, job_id, deck_id, deck_name, trunk_id, trunk_name, run_at"
            " FROM assignments WHERE status='pending' ORDER BY run_at, id").fetchall()
    except sqlite3.OperationalError:
        rows = []
    for row in rows:
        pending_count += 1
        due = _parse(row["run_at"])
        if due is not None and (due - current).total_seconds() <= urgent_hours * 3600:
            due_soon.append(dict(row))
    approved = 0
    try:
        approved = int(active.execute(
            "SELECT COUNT(*) FROM jobs WHERE status='approved'").fetchone()[0] or 0)
    except sqlite3.OperationalError:
        pass
    return {
        "pending_assignments": pending_count,
        "due_soon": due_soon,
        "approved_jobs": approved,
    }


def _compose_message(status: str, evaluation: dict, work: dict, *, urgent: bool) -> str:
    prefix = "URGENT: " if urgent else ""
    parts = [f"{prefix}{_STATUS_LABEL.get(status, status)}."]
    failing = evaluation.get("failing") or []
    for check in failing[:5]:
        target = " ".join(part for part in (check.get("method"), check.get("endpoint"))
                          if part) or check.get("name")
        label = check.get("kind_label") or kind_label(check.get("kind"))
        detail = str(check.get("detail") or "").strip()
        if len(detail) > 180:
            detail = detail[:177].rstrip() + "..."
        parts.append(
            f"{target}: {label} ({detail}); first failed "
            f"{check.get('first_failure_at') or 'unknown'}, last success "
            f"{check.get('last_success_at') or 'never'}.")
    if len(failing) > 5:
        parts.append(f"... and {len(failing) - 5} more failing check(s).")
    due_soon = work.get("due_soon") or []
    if due_soon:
        first = due_soon[0]
        parts.append(
            f"Scheduled activation at risk: deck #{first.get('deck_id')} on "
            f"'{first.get('trunk_name')}' due {first.get('run_at')} "
            f"({len(due_soon)} due soon).")
    if work.get("pending_assignments"):
        parts.append(f"{work['pending_assignments']} pending assignment(s) queued.")
    if work.get("approved_jobs"):
        parts.append(f"{work['approved_jobs']} approved job(s) waiting to publish.")
    parts.append(
        "Next step: check the provider's API changelog and update the endpoint/response "
        "mapping in portal.py; paused work resumes automatically when the canary recovers.")
    return " ".join(parts)


def _compose_details(status: str, evaluation: dict, work: dict, *, urgent: bool) -> dict:
    failing = evaluation.get("failing") or []
    return {
        "status": status,
        "urgent": urgent,
        "failing": [{
            "name": check.get("name"),
            "kind": check.get("kind"),
            "kind_label": check.get("kind_label"),
            "method": check.get("method"),
            "endpoint": check.get("endpoint"),
            "detail": check.get("detail"),
            "first_failure_at": check.get("first_failure_at"),
            "last_success_at": check.get("last_success_at"),
        } for check in failing],
        "scheduled_at_risk": [{
            "assignment_id": row.get("id"),
            "job_id": row.get("job_id"),
            "deck_id": row.get("deck_id"),
            "deck_name": row.get("deck_name"),
            "trunk_id": row.get("trunk_id"),
            "trunk_name": row.get("trunk_name"),
            "run_at": row.get("run_at"),
        } for row in (work.get("due_soon") or [])],
        "pending_assignments": work.get("pending_assignments", 0),
        "approved_jobs": work.get("approved_jobs", 0),
    }


def _announce(evaluation: dict, *, now: str, conn: sqlite3.Connection | None) -> dict:
    stamp = _now(now)
    status = str(evaluation.get("status") or UNKNOWN)
    event = None
    message = ""
    details: dict = {}
    level = "info"
    urgent = False
    with _conn(conn) as active:
        last_alert_status = _get_setting(active, _SETTING_LAST_ALERT_STATUS) or UNKNOWN
        last_seen = (_get_setting(active, _SETTING_LAST_SEEN_STATUS)
                     or last_alert_status)
        last_alert_at = _parse(_get_setting(active, _SETTING_LAST_ALERT_AT))
        last_urgent_at = _parse(_get_setting(active, _SETTING_LAST_URGENT_AT))
        now_moment = _parse(stamp) or dt.datetime.now(dt.timezone.utc)
        reminder = max(0, int(config.PORTAL_HEALTH_REMINDER_SECONDS))
        elapsed = ((now_moment - last_alert_at).total_seconds()
                   if last_alert_at is not None else None)
        reminder_due = elapsed is None or reminder == 0 or elapsed >= reminder
        work = _work_at_risk(active, stamp)
        urgent = status == BROKEN and bool(work.get("due_soon"))
        urgent_elapsed = ((now_moment - last_urgent_at).total_seconds()
                          if last_urgent_at is not None else None)
        urgent_cooldown = min(reminder, 900) if reminder > 0 else 900
        urgent_due = urgent and (last_urgent_at is None or urgent_elapsed is None
                                 or urgent_elapsed >= urgent_cooldown)
        changed = status == BROKEN and (last_alert_status != BROKEN
                                        or last_seen == DEGRADED)
        if status == OK:
            if last_alert_status == BROKEN:
                event = "portal_api_recovered"
                message = ("Portal API recovered: the portal checks pass again; "
                           "paused worker operations will resume.")
                details = {"status": status, "checks": evaluation.get("checks", [])}
                with active:
                    _set_setting(active, _SETTING_LAST_ALERT_STATUS, OK)
                    _set_setting(active, _SETTING_LAST_ALERT_AT, stamp)
                    _set_setting(active, _SETTING_LAST_URGENT_AT, "")
            with active:
                _set_setting(active, _SETTING_LAST_SEEN_STATUS, OK)
        elif status == BROKEN:
            if changed or reminder_due or urgent_due:
                event = "portal_api_urgent" if urgent else "portal_api_broken"
                level = "error"
                message = _compose_message(status, evaluation, work, urgent=urgent)
                details = _compose_details(status, evaluation, work, urgent=urgent)
                with active:
                    _set_setting(active, _SETTING_LAST_ALERT_STATUS, BROKEN)
                    _set_setting(active, _SETTING_LAST_ALERT_AT, stamp)
                    if urgent:
                        _set_setting(active, _SETTING_LAST_URGENT_AT, stamp)
            with active:
                _set_setting(active, _SETTING_LAST_SEEN_STATUS, BROKEN)
        else:
            with active:
                _set_setting(active, _SETTING_LAST_SEEN_STATUS, status)
        evaluation["notified"] = event
        evaluation["urgent"] = bool(urgent)
        evaluation["due_soon"] = work.get("due_soon") or []
        evaluation["work_at_risk"] = work
    if event:
        notify.send(event, message, level=level, details=details)
    return evaluation


# ---- read side -----------------------------------------------------------

def summary(conn: sqlite3.Connection | None = None) -> dict:
    """Current persisted health for the dashboard, /system page and ``--status``."""
    with _conn(conn) as active:
        try:
            status = _get_setting(active, _SETTING_OVERALL) or UNKNOWN
            rows = [dict(row) for row in active.execute(
                "SELECT * FROM portal_health ORDER BY check_name").fetchall()]
        except sqlite3.OperationalError:
            status, rows = UNKNOWN, []
    checks = [_public_check(row) for row in rows]
    last_checked = max((check.get("last_checked_at") for check in checks
                        if check.get("last_checked_at")), default=None)
    last_success = max((check.get("last_success_at") for check in checks
                        if check.get("last_success_at")), default=None)
    first_failure = min((check.get("first_failure_at") for check in checks
                         if check.get("first_failure_at")), default=None)
    failing = [check for check in checks if check["status"] != OK]
    return {
        "status": status,
        "level": _STATUS_LEVEL.get(status, "info"),
        "label": _STATUS_LABEL.get(status, status),
        "checks": checks,
        "failing": failing,
        "last_checked_at": last_checked,
        "last_success_at": last_success,
        "first_failure_at": first_failure,
        "blocked": bool(config.PORTAL_HEALTH_ENABLED
                        and config.PORTAL_HEALTH_PAUSE_ON_BROKEN)
                   and status == BROKEN,
        "enabled": bool(config.PORTAL_HEALTH_ENABLED),
    }
