"""Approval rules for dashboard jobs (DASHBOARD_PLAN §7.8 / D4)."""
from __future__ import annotations

import config
from domain import build_deck_name


def delta_full_warning(diff_summary: dict | None) -> dict | None:
    """The Full-vs-Delta detail when the new deck covers too little of the active deck."""
    if not diff_summary:
        return None
    counts = diff_summary.get("counts") or {}
    if counts.get("unavailable"):
        return None
    active = int(counts.get("active_prefix_count") or 0)
    prefixes = int(counts.get("prefix_count") or 0)
    if active <= 0:
        return None
    ratio = prefixes / active
    if ratio < config.PREFIX_COUNT_FULL_WARN:
        return {"prefix_count": prefixes, "active_prefix_count": active,
                "ratio": ratio, "threshold": config.PREFIX_COUNT_FULL_WARN}
    return None


def deck_name_for(job: dict, trunk: dict | None) -> str | None:
    if trunk is None or not job.get("effective_date"):
        return None
    return build_deck_name(trunk["name"], job["effective_date"])


def checklist(job: dict, findings: list[dict], diff_summary: dict | None, *,
              trunk: dict | None, diff_progress: dict | None = None,
              reprocess_needed: bool = False) -> list[str]:
    """Everything that blocks approval, in the order the operator should fix it."""
    blockers: list[str] = []
    if reprocess_needed:
        blockers.append(
            "Inputs changed since processing — click Reprocess deck before approving.")
    if any(f["severity"] == "error" for f in findings):
        blockers.append("Fix the validation errors in Preview before approving.")
    if diff_summary is None or diff_summary["counts"].get("unavailable"):
        state = (diff_progress or {}).get("state")
        pending_new_diff = (
            diff_summary is None and state != "failed"
            and bool(job.get("converted_row_count")))
        if state in ("queued", "running") or pending_new_diff:
            blockers.append(
                "Rate comparison is still computing - approval will unlock when it finishes.")
        else:
            blockers.append(
                "Rate comparison against the current deck is unavailable - approval is blocked.")
    if not job.get("billing_cycle_confirmed"):
        blockers.append("Confirm the billing cycle on the Understood tab.")
    if trunk is None:
        blockers.append("Choose a valid trunk on the Understood tab.")
    elif not job.get("effective_date") or deck_name_for(job, trunk) is None:
        blockers.append("Set an effective date on the Understood tab.")
    if not job.get("converted_row_count"):
        blockers.append("There is no converted deck to upload.")
    return blockers
