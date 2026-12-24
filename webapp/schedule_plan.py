"""Pure activation-scheduling helpers shared by the Activate route handlers.

Validates the requested time and computes the UTC ``run_at`` / deck name without touching the
database, so the same rules are unit-tested directly.
"""
from __future__ import annotations

import datetime as dt

import approvals
import config
from webapp.routes.job_status import _parse_schedule


def truthy(value) -> bool:
    return str(value or "").strip().lower() in ("1", "on", "true", "yes")


def plan_scheduled_activation(
    job: dict,
    trunk: dict,
    *,
    activate_date: str,
    activate_time: str,
    replace_existing: str,
    now_moment: dt.datetime,
) -> dict:
    """Validate a scheduled activation request; ``errors`` is empty when it may be queued."""
    replace = truthy(replace_existing)
    values = {"activate_date": activate_date, "activate_time": activate_time,
              "replace_existing": replace}
    try:
        moment = _parse_schedule(activate_date, activate_time)
    except ValueError as exc:
        return {"errors": [str(exc)], "values": values, "run_at": None,
                "deck_name": "", "replace": replace, "moment": None}
    if moment < now_moment + dt.timedelta(minutes=2):
        return {"errors": ["activation time must be at least 2 minutes in the future (UTC)"],
                "values": values, "run_at": None, "deck_name": "", "replace": replace,
                "moment": None}
    deck_name = (job.get("requested_deck_name")
                 or approvals.deck_name_for(job, trunk) or "")
    return {"errors": [], "values": values, "run_at": moment.strftime(config.UTC_FORMAT),
            "deck_name": deck_name, "replace": replace, "moment": moment}


def plan_immediate_activation(job: dict, trunk: dict, *, replace_existing: str,
                              now_moment: dt.datetime) -> dict:
    """The immediate path queues activation at ``now_moment`` with the same payload shape."""
    deck_name = (job.get("requested_deck_name")
                 or approvals.deck_name_for(job, trunk) or "")
    return {"replace": truthy(replace_existing),
            "run_at": now_moment.strftime(config.UTC_FORMAT),
            "deck_name": deck_name,
            "values": {"replace_existing": truthy(replace_existing)}}
