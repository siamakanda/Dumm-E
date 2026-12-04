"""Scheduling and running rate-deck assignments (AGENTS.md step 7).

Two entry points:
- ``schedule_after_upload`` asks the human for a date and writes a pending job.
- ``run_due`` is the worker: it assigns every due job and records the result.
"""
from __future__ import annotations

from typing import Any

import assignments
import config
from dates import display_date, display_utc, require_date, utc_midnight
from domain import MissingInput
from prompting import ask_confirm, ask_prefilled
from ui import console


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
    previous = _current_deck_id(portal, trunk)

    job_id = assignments.schedule(
        deck_id=deck_id,
        deck_name=deck_name,
        trunk_id=int(trunk["id"]),
        trunk_name=trunk_name,
        run_at=run_at,
        previous_deck_id=previous,
    )
    console.ok(f"scheduled deck {deck_id} -> {trunk_name} at {display_utc(run_at)}")

    if run_at <= now:
        console.field("When", console.dim("due now - assigning immediately"))
        result = run_job(portal, job_id, now=now)
        return result or {"job_id": job_id, "status": assignments.PENDING}
    console.field("Runs", console.dim("hourly worker - install with install-scheduler.ps1"))
    return {"job_id": job_id, "status": assignments.PENDING, "run_at": run_at}


def run_job(portal, job_id: int, *, now: str | None = None) -> dict[str, Any] | None:
    """Assign one specific job (used for the immediate path, not the whole queue)."""
    now = now or assignments.now_utc()
    conn = assignments.connect()
    try:
        job = assignments.get(job_id, conn=conn)
        if not job or job["status"] != assignments.PENDING:
            return None
        if not assignments.claim(job_id, now, conn=conn):
            return None
        return _run_one(portal, job, conn)
    finally:
        conn.close()


def run_due(portal, *, now: str | None = None) -> list[dict[str, Any]]:
    """Assign every pending job whose run time has arrived; return one result per attempt."""
    now = now or assignments.now_utc()
    conn = assignments.connect()
    results: list[dict[str, Any]] = []
    try:
        assignments.reclaim_stale(now, conn=conn)
        for job in assignments.due(now, conn=conn):
            if not assignments.claim(job["id"], now, conn=conn):
                continue
            results.append(_run_one(portal, job, conn))
    finally:
        conn.close()
    return results


def report_results(results: list[dict[str, Any]]) -> None:
    """Summarise what the worker did."""
    if not results:
        console.ok("no assignments are due")
        return
    done = sum(1 for result in results if result["status"] == assignments.DONE)
    retry = sum(1 for result in results if result.get("will_retry"))
    failed = len(results) - done - retry
    console.field("Assigned", f"{done} done", f"{retry} to retry" if retry else "")
    if failed:
        console.warn(f"{failed} assignment(s) failed and will not be retried")


def _run_one(portal, job: dict, conn) -> dict[str, Any]:
    job = {**job, "attempts": int(job["attempts"]) + 1}
    result: dict[str, Any] = {"job_id": job["id"], "deck_id": job["deck_id"],
                              "trunk_id": job["trunk_id"], "status": assignments.RUNNING}
    try:
        trunk = portal.get_trunk(job["trunk_id"])
        previous = trunk.get("rate_deck_id")
        if previous == job["deck_id"]:
            result.update(status=assignments.DONE, note="already assigned")
            assignments.finish(job["id"], assignments.DONE, conn=conn)
        else:
            _require_deck(portal.get_deck(job["deck_id"]))
            assignments.set_previous_deck(job["id"], previous, conn=conn)
            job = {**job, "previous_deck_id": previous}
            response = portal.assign_rate_deck(job["trunk_id"], job["deck_id"], trunk=trunk)
            result.update(status=assignments.DONE, response=response)
            assignments.finish(job["id"], assignments.DONE, conn=conn)
        console.ok(f"deck {job['deck_id']} assigned to '{job['trunk_name']}'")
    except Exception as exc:  # noqa: BLE001 - a bad job must not stop the others
        retry = job["attempts"] < config.ASSIGN_MAX_ATTEMPTS
        status = assignments.PENDING if retry else assignments.FAILED
        assignments.finish(job["id"], status, error=str(exc), conn=conn)
        result.update(status=assignments.FAILED, error=str(exc), will_retry=retry)
        console.fail(f"deck {job['deck_id']} -> '{job['trunk_name']}': {exc}"
                     + (console.dim(" (will retry)") if retry else ""))
    _audit(job, result)
    return result


def _require_deck(deck: dict) -> None:
    if not deck.get("enabled"):
        raise ValueError(f"deck {deck.get('id')} is disabled")
    if int(deck.get("rate_count") or 0) <= 0:
        raise ValueError(f"deck {deck.get('id')} has no rates to assign")


def _current_deck_id(portal, trunk: dict) -> int | None:
    """Best-effort snapshot of the trunk's current deck, kept for rollback."""
    if "rate_deck_id" in trunk:
        return trunk.get("rate_deck_id")
    try:
        return portal.get_trunk(int(trunk["id"])).get("rate_deck_id")
    except Exception:  # noqa: BLE001 - the snapshot is optional
        return None


def _audit(job: dict, result: dict) -> None:
    record = {**{k: job.get(k) for k in
                 ("id", "deck_id", "deck_name", "trunk_id", "trunk_name", "run_at",
                  "previous_deck_id", "attempts")},
              "status": result["status"]}
    if result.get("error"):
        record["error"] = result["error"]
    if result.get("response") is not None:
        record["response"] = result["response"]
    config.append_jsonl(config.ASSIGNMENTS_AUDIT, record)
