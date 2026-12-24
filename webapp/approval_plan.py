"""Pure approval planning: acknowledgements, activation mode and schedule validation.

Kept out of the route handler so the rules can be unit-tested without HTTP or a database.
The caller supplies the rows already loaded for the job and its trunk.
"""
from __future__ import annotations

import datetime as dt

import approvals
import assignments
import config
from webapp.routes.job_status import _is_reprocess_needed, _parse_schedule


def _truthy(value) -> bool:
    return str(value or "").strip().lower() in ("1", "on", "true", "yes")


def _busy_text(row: dict) -> str:
    return f"{row.get('deck_name') or 'deck'} at {row.get('run_at')}"


def plan_approval(
    job: dict,
    findings: list[dict],
    diff_summary: dict | None,
    *,
    trunk: dict | None,
    diff_progress: dict | None,
    files: list[dict],
    form,
    activation: str,
    activate_date: str,
    activate_time: str,
    replace_existing: str,
    trunk_assignments: list[dict],
    now_moment: dt.datetime,
) -> dict:
    """Validate an approval request and decide how/when the deck activates.

    Returns ``errors`` plus the normalized choices the route persists when there are none.
    """
    deck_name = approvals.deck_name_for(job, trunk)
    errors = approvals.checklist(
        job, findings, diff_summary, trunk=trunk, diff_progress=diff_progress,
        reprocess_needed=_is_reprocess_needed(job, files))
    warnings = [f for f in findings if f["severity"] == "warn"]
    acknowledged = [int(f["id"]) for f in warnings
                    if _truthy(form.get(f"ack_{f['id']}"))]
    missing = [f for f in warnings if int(f["id"]) not in acknowledged]
    if missing:
        errors.append(
            f"Acknowledge all {len(warnings)} warning(s) before approving "
            f"({len(missing)} remaining).")
    delta_warning = approvals.delta_full_warning(diff_summary)
    delta_ack = _truthy(form.get("ack_delta_full"))
    if delta_warning and not delta_ack:
        errors.append("Acknowledge the low-coverage warning before approving.")

    raw_mode = str(activation or "").strip().lower()
    if raw_mode in ("immediate", "now", "activate_now", "activate_immediately"):
        activation_mode = "immediate"
    elif raw_mode == "scheduled":
        activation_mode = "scheduled"
    elif raw_mode in ("later", "publish_only", ""):
        activation_mode = "later"
    else:
        activation_mode = "later"
        errors.append("Choose when the deck should activate (schedule, later or immediately).")

    replace = _truthy(replace_existing)
    planned_run_at = None
    busy = [row for row in trunk_assignments
            if row.get("status") in (assignments.PENDING, assignments.RUNNING)]
    if activation_mode == "immediate" and job.get("trunk_id") is not None:
        if busy:
            errors.append(
                "Cannot activate immediately: another activation is already "
                f"scheduled/running on this trunk ({_busy_text(busy[0])}). "
                "Cancel or replace it first.")
    elif activation_mode == "scheduled":
        try:
            moment = _parse_schedule(activate_date, activate_time)
        except ValueError as exc:
            errors.append(str(exc))
        else:
            if moment < now_moment + dt.timedelta(minutes=2):
                errors.append(
                    "activation time must be at least 2 minutes in the future (UTC)")
            elif job.get("trunk_id") is not None:
                planned_run_at = moment.strftime(config.UTC_FORMAT)
                running = [row for row in busy
                           if row.get("status") == assignments.RUNNING]
                pending = [row for row in busy
                           if row.get("status") == assignments.PENDING]
                if running:
                    errors.append(
                        "Cannot schedule activation: an activation is already running on "
                        f"this trunk ({running[0].get('deck_name') or 'deck'}).")
                    planned_run_at = None
                elif pending and not replace:
                    errors.append(
                        "Another activation is already scheduled on this trunk "
                        f"({_busy_text(pending[0])}). "
                        "Tick Replace existing schedule to replace it.")
                    planned_run_at = None
    return {
        "errors": errors,
        "deck_name": deck_name,
        "acknowledged": acknowledged,
        "delta_ack": delta_ack,
        "delta_warning": bool(delta_warning),
        "activation_mode": activation_mode,
        "replace": replace,
        "planned_run_at": planned_run_at,
    }
