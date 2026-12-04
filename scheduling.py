"""The interactive assignment step: ask for a date and queue the job."""
from __future__ import annotations

import os
import subprocess
from typing import Any

import assignments
import config
from dates import display_date, display_utc, require_date, utc_midnight
from domain import MissingInput
from prompting import ask_confirm, ask_prefilled
from ui import console
from worker import run_job


def scheduler_installed() -> bool | None:
    """True/False when we can ask Task Scheduler, ``None`` elsewhere (e.g. Linux)."""
    if os.name != "nt":
        return None
    try:
        result = subprocess.run(
            ["schtasks", "/Query", "/TN", config.SCHEDULER_TASK_NAME],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.returncode == 0


def schedule_after_upload(
    portal,
    *,
    deck_id: int,
    deck_name: str,
    trunk: dict,
    effective_date: str | None,
    ask,
    assign_date: str | None = None,
    assign_now: bool = False,
    now: str | None = None,
) -> dict[str, Any] | None:
    """Ask whether/where to schedule the assignment and persist a pending job."""
    now = now or assignments.now_utc()
    trunk_name = str(trunk.get("name", ""))
    console.section("Schedule deck assignment")
    console.field("Deck", console.bold(f"{deck_name or deck_id}"), f"id {deck_id}")
    console.field("Trunk", console.bold(trunk_name))

    if not assign_now and assign_date is None:
        try:
            confirmed = ask_confirm(
                ask, f"assign deck {deck_id} to '{trunk_name}' on a date? [Y/n]", default=True)
        except MissingInput:
            console.field("Assignment", console.dim("skipped - not interactive"))
            return None
        if not confirmed:
            console.field("Assignment", console.dim("skipped"))
            return None

    default = display_date(effective_date) if effective_date else display_date(now[:10])
    if assign_now and assign_date is None:
        date_text = default
    else:
        date_text = assign_date or ask_prefilled(
            ask, "assignment date (MM/DD/YYYY)", default, validate=require_date)
    run_at = utc_midnight(date_text)

    job_id = assignments.schedule(
        deck_id=deck_id,
        deck_name=deck_name,
        trunk_id=int(trunk["id"]),
        trunk_name=trunk_name,
        run_at=run_at,
    )
    console.ok(f"scheduled deck {deck_id} -> {trunk_name} at {display_utc(run_at)}")

    if run_at <= now:
        console.field("When", console.dim("due now - assigning immediately"))
        result = run_job(portal, job_id, now=now)
        return result or {"job_id": job_id, "status": assignments.PENDING}
    installed = scheduler_installed()
    if installed:
        console.field("Worker", console.dim("hourly - installed"))
    elif installed is False:
        installer = config.ROOT / "install.bat"
        console.field("Worker", console.dim("hourly - not installed yet"))
        console.field("Install", console.dim(f'run "{installer}" once'))
    else:
        console.field("Worker", console.dim("hourly (run install.bat once)"))
    return {"job_id": job_id, "status": assignments.PENDING, "run_at": run_at}
