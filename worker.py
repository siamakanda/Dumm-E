"""The assignment worker: assign due jobs and record the outcome.

The interactive scheduling step lives in ``scheduling.py``; this module only runs jobs.
"""
from __future__ import annotations

from typing import Any

import assignments
import config
import db
import deck_ownership
import directory
import jobs
import notify
import portal_health
from portal import PortalContractError, is_definitive_kind, kind_label
from publish import warn_reload_pending
from ui import console

_UNSET = object()


def _record_active_deck(trunk_id, deck_id, *, portal=None, conn=None, now=None) -> None:
    """Keep the local trunk cache in step after a successful live trunk change."""
    try:
        directory.record_active_deck(trunk_id, deck_id, portal=portal, conn=conn, now=now)
    except Exception:  # noqa: BLE001 - cache refresh must never undo a successful switch
        pass


def run_job(portal, job_id: int, *, now: str | None = None) -> dict[str, Any] | None:
    """Assign one specific job (used for the immediate path, not the whole queue)."""
    now = now or assignments.now_utc()
    conn = assignments.connect()
    try:
        job = assignments.get(job_id, conn=conn)
        if not job or job["status"] != assignments.PENDING:
            return None
        if not assignments.claim(job_id, now, conn=conn, trunk_id=job["trunk_id"]):
            current = assignments.get(job_id, conn=conn)
            if current and current["status"] == assignments.PENDING:
                return {
                    "job_id": job_id, "deck_id": job["deck_id"],
                    "deck_name": job["deck_name"], "trunk_id": job["trunk_id"],
                    "trunk_name": job["trunk_name"], "status": assignments.PENDING,
                    "note": "another assignment is running on this trunk; it will run next time",
                }
            return None
        result = _run_one(portal, job, conn, now)
        report_job(result)
        return result
    finally:
        conn.close()


def run_due(portal, *, now: str | None = None) -> list[dict[str, Any]]:
    """Assign every pending job whose run time has arrived; return one result per attempt."""
    now = now or assignments.now_utc()
    conn = assignments.connect()
    results: list[dict[str, Any]] = []
    try:
        assignments.reclaim_stale(now, stale_after_minutes=config.ASSIGN_STALE_MINUTES, conn=conn)
        max_late = config.ASSIGN_MAX_LATENESS_HOURS * 3600
        for job in assignments.due(now, conn=conn):
            if portal_health.blocks_mutations():
                break
            effective_due = job.get("next_attempt_at") or job["run_at"]
            lateness = assignments.lateness_seconds(effective_due, now)
            if lateness is not None and lateness > max_late:
                results.append(_fail_missed(job, now, conn, lateness))
                continue
            if not assignments.claim(job["id"], now, conn=conn,
                                     trunk_id=job["trunk_id"]):
                continue
            results.append(_run_one(portal, job, conn, now))
    finally:
        conn.close()
    return results


def _fail_missed(job: dict, now: str, conn, lateness_seconds: int) -> dict[str, Any]:
    """A pending assignment missed by more than the configured limit is failed, not run."""
    hours = lateness_seconds / 3600
    reason = (f"missed schedule by {hours:.1f} hours "
              f"(limit {config.ASSIGN_MAX_LATENESS_HOURS}h) - marked failed; "
              "review and reschedule")
    assignments.finish(job["id"], assignments.FAILED, error=reason, conn=conn, now=now)
    dashboard_job_id = job.get("job_id")
    if dashboard_job_id is not None:
        details = {"assignment_id": job["id"], "run_at": job["run_at"],
                   "lateness_hours": round(hours, 2), "reason": reason}
        try:
            current = jobs.get_job(int(dashboard_job_id))
            if current and current["status"] == "scheduled":
                jobs.transition(int(dashboard_job_id), "uploaded",
                                action="missed_schedule", actor="system",
                                details=details)
            elif current:
                jobs.log_event(int(dashboard_job_id), "missed_schedule", actor="system",
                               details=details, from_status=current["status"],
                               to_status=current["status"])
        except Exception as exc:  # noqa: BLE001 - the missed assignment is already recorded
            console.warn(f"could not update job {dashboard_job_id} after missed schedule: {exc}")
    result = {
        "job_id": job["id"], "deck_id": job["deck_id"], "deck_name": job.get("deck_name"),
        "trunk_id": job["trunk_id"], "trunk_name": job["trunk_name"],
        "status": assignments.FAILED, "error": reason, "will_retry": False,
        "missed": True, "dashboard_job_id": dashboard_job_id,
    }
    notify.send(
        "assignment_missed",
        f"Assignment #{job['id']} for deck #{job['deck_id']} on '{job['trunk_name']}' "
        f"was missed by {hours:.1f}h and marked failed; review and reschedule it.",
        job_id=int(dashboard_job_id) if dashboard_job_id is not None else None,
        details={"assignment_id": job["id"], "deck_id": job["deck_id"],
                 "run_at": job["run_at"], "lateness_hours": round(hours, 2)},
    )
    return result


_OVERDUE_DEDUPE_SECONDS = 30 * 24 * 3600


def _overdue_reason(job: dict, *, portal_blocked: bool) -> str:
    error = str(job.get("last_error") or "").strip()
    next_attempt = job.get("next_attempt_at")
    if portal_blocked:
        reason = "Portal API health is blocking mutations - the activation is paused."
        if error:
            reason += f" Last error: {error}."
        return reason
    if error and next_attempt:
        return (f"Last activation attempt failed: {error}. "
                f"Next retry is scheduled for {next_attempt}.")
    if error:
        return f"Last activation attempt failed: {error}."
    if next_attempt:
        return f"Next activation attempt is scheduled for {next_attempt}."
    return ("The worker was unavailable at the scheduled time or the activation did not run.")


def notify_overdue_assignments(now: str | None = None, *,
                               conn=None) -> list[dict[str, Any]]:
    """Notify once per schedule when a pending assignment is still not active after its grace.

    Called on every worker tick, including ticks where portal health blocks mutations (the
    scheduled activation never ran). Deduplication is keyed by assignment id + scheduled run_at,
    so rescheduling to a new time can alert again while repeated ticks stay quiet.
    """
    stamp = now or db.now_utc()
    grace = max(0, int(config.ASSIGN_OVERDUE_GRACE_SECONDS))
    max_late = int(config.ASSIGN_MAX_LATENESS_HOURS) * 3600
    try:
        portal_blocked = bool(portal_health.blocks_mutations())
    except Exception:  # noqa: BLE001 - health lookup must not stop the overdue check
        portal_blocked = False
    overdue: list[dict[str, Any]] = []
    for job in assignments.list_all(status=assignments.PENDING, conn=conn):
        late = assignments.lateness_seconds(job["run_at"], stamp)
        if late is None or late < grace:
            continue
        effective_due = job.get("next_attempt_at") or job["run_at"]
        effective_late = assignments.lateness_seconds(effective_due, stamp)
        if effective_late is not None and effective_late > max_late:
            # run_due's missed-schedule policy will mark it failed and email assignment_missed.
            continue
        dashboard_job_id = job.get("job_id")
        deck_name = job.get("deck_name") or f"Deck #{job.get('deck_id')}"
        trunk_name = job.get("trunk_name") or f"trunk #{job.get('trunk_id')}"
        reason = _overdue_reason(job, portal_blocked=portal_blocked)
        message = (
            f"Scheduled activation of deck '{deck_name}' (#{job.get('deck_id')}) on "
            f"'{trunk_name}' was due at {job.get('run_at')} but the deck is not active. "
            f"{reason}")
        details = {
            "assignment_id": job.get("id"),
            "deck_id": job.get("deck_id"),
            "deck_name": deck_name,
            "trunk_id": job.get("trunk_id"),
            "trunk_name": trunk_name,
            "dashboard_job_id": (int(dashboard_job_id)
                                 if dashboard_job_id is not None else None),
            "run_at": job.get("run_at"),
            "status": job.get("status"),
            "next_attempt_at": job.get("next_attempt_at"),
            "reason": reason,
        }
        if job.get("last_error"):
            details["error"] = job.get("last_error")
        try:
            outcome = notify.send(
                "scheduled_activation_overdue", message,
                job_id=int(dashboard_job_id) if dashboard_job_id is not None else None,
                details=details,
                dedupe_key=f"assignment_overdue:{job.get('id')}:{job.get('run_at')}",
                cooldown_seconds=_OVERDUE_DEDUPE_SECONDS)
        except Exception as exc:  # noqa: BLE001 - notification must not stop the worker tick
            console.warn(f"could not send the overdue activation notification: {exc}")
            continue
        if (isinstance(outcome, dict)
                and (outcome.get("deduplicated") or outcome.get("skipped"))):
            continue
        overdue.append({
            "assignment_id": job.get("id"),
            "dashboard_job_id": (int(dashboard_job_id)
                                 if dashboard_job_id is not None else None),
            "deck_id": job.get("deck_id"),
            "trunk_id": job.get("trunk_id"),
            "run_at": job.get("run_at"),
            "status": job.get("status"),
        })
    return overdue


def rollback_job(portal, job_id: int, *, now: str | None = None) -> dict[str, Any]:
    """Put a trunk back on the deck it had before this job ran.

    Refuses unless the job actually completed, because rolling back a job that never touched
    the trunk would overwrite a live assignment with stale history. The prior deck is restored
    as a plain ``rate_deck_id`` PATCH - or cleared when the trunk had none - and the reversal is
    stamped on the row and appended to the audit trail.
    """
    now = now or assignments.now_utc()
    conn = assignments.connect()
    try:
        job = assignments.get(job_id, conn=conn)
        if not job:
            return _refused(job_id, "not found")
        if job["status"] != assignments.DONE:
            return _refused(job_id, f"only a completed job can be rolled back (it is "
                                    f"'{job['status']}')")
        if job.get("rolled_back_at"):
            return _refused(job_id, "already rolled back")
        if not int(job.get("previous_captured") or 0):
            return _refused(job_id, "the previous deck was never recorded, so there is nothing "
                                    "to restore")

        trunk = portal.get_trunk(job["trunk_id"])
        current = trunk.get("rate_deck_id")
        target = job["previous_deck_id"]
        if current != job["deck_id"]:
            # ``None`` is a change too: someone deliberately cleared the field.
            shown = f"#{current}" if current is not None else "no deck"
            return _refused(job_id, f"trunk '{job['trunk_name']}' was re-pointed afterwards "
                                    f"(now {shown}) - rolling back would overwrite that")

        response = portal.assign_rate_deck(job["trunk_id"], target)
        # I6 for the reverse direction too: confirm the trunk really points at the old deck
        # before claiming the rollback succeeded.
        actual = portal.get_trunk(job["trunk_id"]).get("rate_deck_id")
        if actual != target:
            return _refused(job_id, f"rollback readback mismatch: trunk points at "
                                    f"{_deck_label(actual)}, expected {_deck_label(target)}")
        if not assignments.mark_rolled_back(job_id, conn=conn, now=now):
            return _refused(job_id, "already rolled back")
        _record_active_deck(job["trunk_id"], target, portal=portal, conn=conn, now=now)
        _clear_health_paths(now, [
            ("PATCH", f"carrier-trunks/{job['trunk_id']}"),
            ("GET", f"carrier-trunks/{job['trunk_id']}"),
        ])
        result = {
            "job_id": job_id, "deck_id": job["deck_id"], "trunk_id": job["trunk_id"],
            "trunk_name": job["trunk_name"], "restored_deck_id": target,
            "status": assignments.DONE, "rolled_back": True, "response": response,
        }
        result.update(_delete_rolled_back_deck(portal, job["deck_id"]))
    except Exception as exc:  # noqa: BLE001 - report the failure, never crash the panel
        if portal_health.is_recordable_failure(exc):
            try:
                portal_health.note_operation_failure(exc, now=now)
            except Exception:  # noqa: BLE001 - health reporting is best-effort
                pass
        return _refused(job_id, str(exc))
    finally:
        conn.close()
    _audit_rollback(result)
    restored = f"deck #{target}" if target is not None else "no deck"
    outcome = ""
    if result.get("deck_deleted"):
        outcome = f"; deck #{result['deck_id']} deleted from the switch"
    elif result.get("deck_delete_error"):
        outcome = (f"; deck #{result['deck_id']} was kept (delete failed: "
                   f"{result['deck_delete_error']})")
    elif result.get("deck_delete_skipped"):
        outcome = f"; deck #{result['deck_id']} was kept ({result['deck_delete_skipped']})"
    notify.send(
        "rollback",
        f"Rollback complete: deck #{result['deck_id']} on '{result['trunk_name']}' "
        f"restored to {restored}{outcome}",
        job_id=job.get("job_id"),
        details={"assignment_id": job_id, "deck_id": result["deck_id"],
                 "restored_deck_id": target,
                 "deck_deleted": result.get("deck_deleted"),
                 "deck_delete_skipped": result.get("deck_delete_skipped"),
                 "deck_delete_error": result.get("deck_delete_error")},
    )
    return result


def _deck_reference(portal, deck_id: int) -> str | None:
    """Why the deck is still referenced elsewhere (or cannot be verified), else ``None``."""
    list_trunks = getattr(portal, "list_trunks", None)
    get_deck = getattr(portal, "get_deck", None)
    checked = False
    if callable(list_trunks):
        checked = True
        try:
            trunks = list_trunks() or []
        except Exception as exc:  # noqa: BLE001
            return f"could not verify deck references: {exc}"
        names = []
        for trunk in trunks:
            if not isinstance(trunk, dict):
                continue
            if (trunk.get("rate_deck_id") == deck_id
                    or trunk.get("inbound_rate_deck_id") == deck_id):
                names.append(str(trunk.get("name") or trunk.get("id") or "trunk"))
        if names:
            return f"still assigned to trunk(s): {', '.join(names)}"
    if callable(get_deck):
        checked = True
        try:
            deck = get_deck(deck_id) or {}
            assigned = int(deck.get("assigned_count") or 0)
        except Exception as exc:  # noqa: BLE001
            return f"could not verify deck references: {exc}"
        if assigned > 0:
            return f"still assigned to {assigned} trunk(s)"
    if not checked:
        return "portal cannot verify whether the deck is still referenced"
    return None


def _delete_rolled_back_deck(portal, deck_id) -> dict[str, Any]:
    """Delete the rolled-back deck only when Dumm-E owns it and nothing still references it.

    Best effort: a refusal or delete error never undoes the successful trunk restore; the
    result records whether it was deleted, skipped (with a reason) or failed.
    """
    outcome: dict[str, Any] = {"deck_deleted": False, "deck_delete_skipped": None,
                               "deck_delete_error": None}
    try:
        target = int(deck_id)
    except (TypeError, ValueError):
        outcome["deck_delete_skipped"] = "no valid deck id recorded"
        return outcome
    if not deck_ownership.is_owned(target):
        outcome["deck_delete_skipped"] = "deck was not created by Dumm-E"
        return outcome
    reason = _deck_reference(portal, target)
    if reason:
        outcome["deck_delete_skipped"] = reason
        return outcome
    deleter = getattr(portal, "delete_rate_deck", None)
    if not callable(deleter):
        outcome["deck_delete_skipped"] = "portal client cannot delete a deck"
        return outcome
    try:
        deleted = deleter(target)
    except Exception as exc:  # noqa: BLE001
        outcome["deck_delete_error"] = str(exc)
        return outcome
    if deleted:
        deck_ownership.forget(target)
        outcome["deck_deleted"] = True
    else:
        outcome["deck_delete_error"] = "the switch did not delete the deck"
    return outcome


def _refused(job_id: int, reason: str) -> dict[str, Any]:
    notify.send(
        "rollback_failed",
        f"Rollback refused or failed for assignment #{job_id}: {reason}",
        details={"assignment_id": job_id, "reason": reason},
    )
    return {"job_id": job_id, "status": "refused", "error": reason, "rolled_back": False}


def _audit_rollback(result: dict[str, Any]) -> None:
    record = {
        "id": result["job_id"], "deck_id": result["deck_id"],
        "trunk_id": result["trunk_id"], "trunk_name": result["trunk_name"],
        "status": "rolled_back", "restored_deck_id": result["restored_deck_id"],
        "response": result.get("response"),
    }
    for key in ("deck_deleted", "deck_delete_skipped", "deck_delete_error"):
        if result.get(key) is not None:
            record[key] = result[key]
    try:
        config.append_jsonl(config.ASSIGNMENTS_AUDIT, record)
    except OSError as exc:
        console.warn(f"could not write the rollback audit: {exc}")


def report_rollback(result: dict[str, Any]) -> None:
    """One human line for a rollback attempt."""
    if not result.get("rolled_back"):
        console.fail(f"job {result['job_id']}: {console.reason(result.get('error'))}")
        return
    target = result["restored_deck_id"]
    restored = f"deck #{target}" if target is not None else "no deck"
    console.ok(f"job {result['job_id']}: '{result['trunk_name']}' put back on {restored}")
    deck_id = result.get("deck_id")
    if deck_id is None:
        return
    if result.get("deck_deleted"):
        console.ok(f"deck #{deck_id} deleted from the switch")
    elif result.get("deck_delete_error"):
        console.warn(f"deck #{deck_id} was kept - delete failed: {result['deck_delete_error']}")
    elif result.get("deck_delete_skipped"):
        console.warn(f"deck #{deck_id} was kept: {result['deck_delete_skipped']}")


def report_job(result: dict[str, Any]) -> None:
    """One human-readable line for a processed job."""
    deck, trunk = result.get("deck_id"), result.get("trunk_name")
    if result["status"] == assignments.DONE:
        note = console.dim(" (already assigned)") if result.get("note") else ""
        console.ok(f"deck {deck} assigned to '{trunk}'{note}")
        if result.get("reload_pushed") is False:
            warn_reload_pending("assignment")
        return
    retry = console.dim(" (will retry)") if result.get("will_retry") else ""
    console.fail(f"deck {deck} -> '{trunk}': {console.reason(result.get('error'))}{retry}")


def report_results(results: list[dict[str, Any]]) -> int:
    """List every processed job and return the worker's exit code."""
    if not results:
        console.ok("no assignments are due")
        return 0
    for result in results:
        report_job(result)
    done = sum(1 for result in results if result["status"] == assignments.DONE)
    retry = sum(1 for result in results if result.get("will_retry"))
    failed = len(results) - done - retry
    console.field("Assigned", f"{done} done", f"{retry} to retry" if retry else "")
    if failed:
        console.warn(f"{failed} assignment(s) failed and will not be retried")
    return 1 if failed else 0


def _clear_health_paths(now: str | None, calls) -> None:
    """Clear live-operation health rows after a successful operation on those endpoints."""
    for method, path in calls:
        try:
            portal_health.clear_operation_failure(method=method, path=path, now=now)
        except Exception:  # noqa: BLE001 - health reporting is best-effort
            pass


def _run_one(portal, job: dict, conn, now: str) -> dict[str, Any]:
    job = {**job, "attempts": int(job["attempts"]) + 1}
    result: dict[str, Any] = {
        "job_id": job["id"], "deck_id": job["deck_id"], "deck_name": job["deck_name"],
        "trunk_id": job["trunk_id"], "trunk_name": job["trunk_name"],
        "dashboard_job_id": job.get("job_id"), "status": assignments.RUNNING,
    }
    try:
        trunk = portal.get_trunk(job["trunk_id"])
        previous = trunk.get("rate_deck_id")
        if previous == job["deck_id"]:
            result.update(status=assignments.DONE, note="already assigned")
            done = assignments.finish(job["id"], assignments.DONE, conn=conn, now=now,
                                      attempts=job["attempts"])
            if not done:
                result.update(status=assignments.FAILED,
                              error="the job was reclaimed by another worker before it finished",
                              will_retry=False)
            else:
                _advance_job(job, _UNSET)
                _record_active_deck(job["trunk_id"], job["deck_id"], portal=portal,
                                    conn=conn, now=now)
                _notify_activated(job, previous=previous, already_assigned=True, now=now)
                _clear_health_paths(now, [
                    ("GET", f"carrier-trunks/{job['trunk_id']}"),
                    ("GET", f"rate-decks/{job['deck_id']}"),
                ])
        else:
            if not assignments.still_claimed(job["id"], job["attempts"], conn=conn):
                result.update(status=assignments.FAILED,
                              error="the job was reclaimed by another worker before it ran",
                              will_retry=False)
                _audit(job, result)
                return result
            _require_deck(portal.get_deck(job["deck_id"]))
            captured = assignments.set_previous_deck(job["id"], previous, conn=conn,
                                                     now=now, attempts=job["attempts"])
            if not captured:
                result.update(status=assignments.FAILED,
                              error="the job was reclaimed by another worker before it ran",
                              will_retry=False)
                _audit(job, result)
                return result
            job = {**job, "previous_deck_id": previous}
            response = portal.assign_rate_deck(job["trunk_id"], job["deck_id"])
            # I6: a 200 from the PATCH is not proof the trunk moved. Read the trunk back and
            # require the deck id to match; a mismatch must fail the job, not be assumed done.
            _verify_assigned(portal, job["trunk_id"], job["deck_id"])
            # The assignment is stored either way, but a missing reload means the switch is
            # still serving the old rates - recorded so the panel can report it.
            result.update(status=assignments.DONE, response=response,
                          reload_pushed=response.get("reload_pushed"))
            done = assignments.finish(job["id"], assignments.DONE, conn=conn, now=now,
                                      attempts=job["attempts"])
            if not done:
                result.update(status=assignments.FAILED,
                              error="the job was reclaimed by another worker before it finished",
                              will_retry=False)
            else:
                _advance_job(job, previous)
                _record_active_deck(job["trunk_id"], job["deck_id"], portal=portal,
                                    conn=conn, now=now)
                _notify_activated(job, previous=previous, response=response, now=now)
                _clear_health_paths(now, [
                    ("PATCH", f"carrier-trunks/{job['trunk_id']}"),
                    ("GET", f"carrier-trunks/{job['trunk_id']}"),
                    ("GET", f"rate-decks/{job['deck_id']}"),
                ])
    except Exception as exc:  # noqa: BLE001 - a bad job must not stop the others
        contract = isinstance(exc, PortalContractError)
        if portal_health.is_recordable_failure(exc):
            try:
                portal_health.note_operation_failure(exc, now=now)
            except Exception:  # noqa: BLE001 - health reporting must not hide the failure
                pass
        definitive = contract and is_definitive_kind(exc.kind)
        error_text = str(exc)
        if contract:
            error_text = f"{error_text} [{kind_label(exc.kind)}]"
        retry = job["attempts"] < config.ASSIGN_MAX_ATTEMPTS and not definitive
        next_attempt_at = None
        if retry:
            minutes = config.ASSIGN_RETRY_BASE_MINUTES * (2 ** (job["attempts"] - 1))
            next_attempt_at = assignments.add_minutes(now, minutes)
        status = assignments.PENDING if retry else assignments.FAILED
        recorded = assignments.finish(job["id"], status, error=error_text, conn=conn,
                                      next_attempt_at=next_attempt_at, now=now,
                                      attempts=job["attempts"])
        result.update(status=assignments.FAILED, error=error_text, will_retry=retry and recorded)
        if not retry and recorded:
            _fail_linked_job(job, error_text, now=now)
    _audit(job, result)
    return result


def _notify_activated(job: dict, *, previous, response: dict | None = None,
                      already_assigned: bool = False,
                      now: str | None = None) -> None:
    """Send the deck-activated notification (email when NOTIFY_CHANNEL=email)."""
    deck_id = job.get("deck_id")
    deck_name = job.get("deck_name") or f"Deck #{deck_id}"
    trunk_id = job.get("trunk_id")
    trunk_name = job.get("trunk_name") or f"trunk #{trunk_id}"
    previous_id = previous if isinstance(previous, int) else None
    previous_text = f"deck #{previous_id}" if previous_id is not None else "no previous deck"
    dashboard_job_id = job.get("job_id")
    suffix = " (it was already assigned)" if already_assigned else ""
    message = (
        f"Rate deck '{deck_name}' (#{deck_id}) is now active on '{trunk_name}' "
        f"(previously {previous_text}){suffix}.")
    details = {
        "assignment_id": job.get("id"),
        "deck_id": deck_id,
        "deck_name": deck_name,
        "trunk_id": trunk_id,
        "trunk_name": trunk_name,
        "previous_deck_id": previous_id,
        "dashboard_job_id": int(dashboard_job_id) if dashboard_job_id is not None else None,
        "already_assigned": bool(already_assigned),
        "reload_pushed": (response or {}).get("reload_pushed"),
        "activated_at": now or db.now_utc(),
    }
    try:
        notify.send(
            "deck_activated", message, level="info",
            job_id=int(dashboard_job_id) if dashboard_job_id is not None else None,
            details=details)
    except Exception as exc:  # noqa: BLE001 - notification must never undo an activation
        console.warn(f"could not send the deck-activated notification: {exc}")


def _fail_linked_job(job: dict, error: str, *, now: str | None = None) -> None:
    """Mark the linked dashboard task failed when its activation will not be retried."""
    job_id = job.get("job_id")
    if not job_id:
        return
    try:
        current = jobs.get_job(int(job_id))
        if current and current["status"] == "scheduled":
            jobs.transition(int(job_id), "failed", action="activation_failed",
                            actor="system", failure_reason=error,
                            failure_stage="activation",
                            details={"assignment_id": job.get("id"),
                                     "deck_id": job.get("deck_id"),
                                     "trunk_id": job.get("trunk_id"),
                                     "error": error})
            notify.send(
                "job_failed",
                f"Job #{job_id} activation failed: {error}. Reschedule the uploaded deck "
                "from the Schedule step.",
                job_id=int(job_id),
                details={"assignment_id": job.get("id"),
                         "deck_id": job.get("deck_id"), "error": error})
    except Exception as exc:  # noqa: BLE001 - never fail an assignment over this update
        console.warn(f"could not update job {job_id} after activation failure: {exc}")


def _advance_job(job: dict, previous) -> None:
    """Move a dashboard job linked to this assignment from scheduled to active."""
    job_id = job.get("job_id")
    if not job_id:
        return
    try:
        if previous is not _UNSET:
            jobs.update_job_fields(int(job_id), previous_deck_id=previous)
        current = jobs.get_job(int(job_id))
        if current and current["status"] == "scheduled":
            jobs.transition(int(job_id), "active", action="activated", actor="system",
                            details={"deck_id": job.get("deck_id"), "readback": True})
    except Exception as exc:  # noqa: BLE001 - never fail a completed assignment over this
        console.warn(f"could not update job {job_id} after activation: {exc}")


def _require_deck(deck: dict) -> None:
    if not deck.get("enabled"):
        raise ValueError(f"deck {deck.get('id')} is disabled")
    if int(deck.get("rate_count") or 0) <= 0:
        raise ValueError(f"deck {deck.get('id')} has no rates to assign")


def _verify_assigned(portal, trunk_id: int, deck_id: int) -> None:
    """Read the trunk back and require it to point at ``deck_id`` (PROJECT_PLAN I6)."""
    actual = portal.get_trunk(trunk_id).get("rate_deck_id")
    if actual != deck_id:
        raise ValueError(
            f"assignment readback mismatch: trunk points at {_deck_label(actual)}, "
            f"expected {_deck_label(deck_id)}")


def _deck_label(deck_id) -> str:
    return f"deck {deck_id}" if deck_id is not None else "no deck"


def _audit(job: dict, result: dict) -> None:
    record = {**{k: job.get(k) for k in
                 ("id", "deck_id", "deck_name", "trunk_id", "trunk_name", "run_at",
                  "previous_deck_id", "attempts")},
              "status": result["status"]}
    if result.get("error"):
        record["error"] = result["error"]
    if result.get("response") is not None:
        record["response"] = result["response"]
    try:
        config.append_jsonl(config.ASSIGNMENTS_AUDIT, record)
    except OSError as exc:
        console.warn(f"could not write the assignment audit: {exc}")
    if result["status"] == assignments.FAILED and not result.get("will_retry"):
        notify.send(
            "assignment_failed",
            f"Assignment #{job.get('id')} for deck {job.get('deck_id')} on "
            f"'{job.get('trunk_name')}' failed: {result.get('error')}",
            job_id=job.get("job_id"),
            details={"assignment_id": job.get("id"), "deck_id": job.get("deck_id"),
                     "error": result.get("error")},
        )
