"""Pure pre-checks for the discard/delete-task route.

Decides whether the request should stop with an HTTP error, re-render the confirmation form,
redirect because a discard is already pending, or proceed to queue/execute the action.
"""
from __future__ import annotations

import jobs


def _truthy(value) -> bool:
    return str(value or "").strip().lower() in ("1", "on", "true", "yes")


def plan_discard(
    job: dict,
    *,
    existing_discard: bool,
    progress: dict | None,
    diff_progress: dict | None,
    active_commands: list,
    confirm_discard: str,
) -> dict:
    status = job["status"]
    is_discard = status in jobs.DISCARDABLE_STATUSES
    if status not in jobs.DELETABLE_STATUSES and not is_discard:
        return {
            "action": None, "is_discard": is_discard, "render_errors": [],
            "http_error": (409, f"task is {status} and cannot be deleted - cancel/rollback "
                                "or finish it first; the switch deck is never deleted from here"),
        }
    confirmed = _truthy(confirm_discard)
    if is_discard and existing_discard:
        if not confirmed:
            return {
                "action": None, "is_discard": True, "http_error": None,
                "render_errors": ["Tick the confirmation box to discard this task."],
            }
        return {"action": "already_requested", "is_discard": True,
                "render_errors": [], "http_error": None}
    progress = progress or {}
    diff_progress = diff_progress or {}
    if (progress.get("state") in ("queued", "running")
            or diff_progress.get("state") in ("queued", "running")
            or active_commands):
        return {
            "action": None, "is_discard": is_discard, "render_errors": [],
            "http_error": (409,
                           "task has work queued or running - wait for it to finish before "
                           "deleting"),
        }
    if not confirmed:
        message = ("Tick the confirmation box to discard this task." if is_discard
                   else "Tick the confirmation box to delete this task.")
        return {"action": None, "is_discard": is_discard, "render_errors": [message],
                "http_error": None}
    return {"action": "discard" if is_discard else "delete", "is_discard": is_discard,
            "render_errors": [], "http_error": None}
