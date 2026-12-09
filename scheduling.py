"""The interactive assignment step: ask for a date and time, then queue the job."""
from __future__ import annotations

import datetime as dt
from typing import Any

import assignments
import config
import scheduler
import worker_schedule
from dates import (display_date, display_local, display_utc, local_now_text,
                   require_date, require_time, to_local_instant, utc_midnight)
from domain import MissingInput
from prompting import ask_confirm, ask_prefilled
from ui import console
from worker import run_job


def schedule_after_upload(
    portal,
    *,
    deck_id: int,
    deck_name: str,
    trunk: dict,
    effective_date: str | None,
    ask,
    assign_date: str | None = None,
    assign_time: str | None = None,
    assign_now: bool = False,
    now: str | None = None,
) -> dict[str, Any] | None:
    """Ask whether/where to schedule the assignment and persist a pending job."""
    now = now or assignments.now_utc()
    trunk_name = str(trunk.get("name", ""))
    console.section("Schedule Deck Assignment")
    console.field("Deck", console.bold(f"{deck_name or deck_id}"), f"id {deck_id}")
    console.field("Trunk", console.bold(trunk_name))

    if not assign_now and assign_date is None:
        try:
            confirmed = ask_confirm(
                ask, "schedule this deck for a date and time? (Y/n)", default=True)
        except MissingInput:
            console.field("Assignment", console.dim("skipped - not interactive"))
            return None
        if not confirmed:
            console.field("Assignment", console.dim("skipped"))
            return None

    default_date = display_date(effective_date) if effective_date else display_date(now[:10])
    if assign_now and assign_date is None:
        # "assign now" means the current instant. Using the effective date's UTC midnight made
        # a deck effective tomorrow queue for tomorrow instead of assigning immediately.
        run_at = now
    elif assign_date and assign_time is None:
        # --assign-date on its own is the automation path and still means 00:00 UTC, so an
        # existing script does not silently shift by the machine's offset.
        run_at = utc_midnight(assign_date)
    else:
        run_at = ask_for_instant(ask, default_date,
                                 assign_time or local_now_text(), assign_date)

    active = assignments.active_for(deck_id, int(trunk["id"]))
    if active:
        raise ValueError(
            f"deck {deck_id} is already queued for '{trunk_name}' at "
            f"{display_utc(active['run_at'])} - cancel or reschedule that job first")

    job_id = assignments.schedule(
        deck_id=deck_id,
        deck_name=deck_name,
        trunk_id=int(trunk["id"]),
        trunk_name=trunk_name,
        run_at=run_at,
        check_active=True,
    )
    console.ok(f"scheduled deck {deck_id} -> {trunk_name} at {display_local(run_at)} "
               f"({display_utc(run_at)})")

    if run_at <= now:
        console.field("When", console.dim("due now - assigning immediately"))
        result = run_job(portal, job_id, now=now)
        if result and result.get("note"):
            console.field("When", console.dim(result["note"]))
        return result or {"job_id": job_id, "status": assignments.PENDING}
    installed = scheduler.installed()
    schedule = worker_schedule.label(scheduler.configured_interval())
    if installed:
        console.field("Worker", console.dim(f"{schedule} - installed"))
    elif installed is False:
        installer = config.ROOT / ("install.sh" if scheduler.backend() == "systemd"
                                   else "install.bat")
        console.field("Worker", console.dim(f"{schedule} - not installed yet"))
        console.field("Install", console.dim(f'run "{installer}" once'))
    else:
        console.field("Worker", console.dim(f"{schedule} (install the worker once)"))
    return {"job_id": job_id, "status": assignments.PENDING, "run_at": run_at}


def ask_for_instant(ask, default_date: str, default_time: str,
                    date_text: str | None = None) -> str:
    """Prompt for a local date and time, returning the matching UTC instant.

    Shared by scheduling and rescheduling so the two cannot drift apart: both ask the same two
    validated questions, both convert exactly once, and both pre-fill what the caller knows.
    """
    chosen_date = date_text or ask_prefilled(
        ask, "assignment date", default_date, validate=require_date)
    chosen_time = ask_prefilled(
        ask, f"assignment time ({_zone_label()})", default_time, validate=require_time)
    return to_local_instant(chosen_date, chosen_time)


def _zone_label() -> str:
    """Name the zone being spoken, so a local time is never mistaken for UTC."""
    return dt.datetime.now().astimezone().strftime("%Z") or "local time"
