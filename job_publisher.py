"""Worker-side publishing of an approved dashboard job: create deck -> upload -> verify (D4/M4).

Never called from the web process. Safe to resume: a pending create intent + a deck of that name
is reused; an already-complete deck row count skips re-uploading.
"""
from __future__ import annotations

import csv
import os
from pathlib import Path

import approvals
import assignments
import db
import deck_ownership
import diff_runner
import directory
import jobs
import notify
import operations
import portal_health
import publish
import timing
import worker
from domain import build_deck_name
from portal import PortalContractError, kind_label


def publish_job(portal, job_id: int, *, conn=None, now: str | None = None) -> str:
    owned = conn is None
    active = conn or db.connect()
    try:
        job = jobs.get_job(job_id, conn=active)
        if job is None:
            raise LookupError(f"job {job_id} not found")
        if job["status"] != "approved":
            return job["status"]
        try:
            with timing.timed("publish_job", scope="publish", job_id=job_id):
                return _publish(portal, job, active, now=now)
        except Exception as exc:  # noqa: BLE001 - report the failure, never crash the tick
            reason = str(exc)
            if portal_health.is_recordable_failure(exc):
                try:
                    portal_health.note_operation_failure(exc, now=now)
                except Exception:  # noqa: BLE001 - health reporting is best-effort
                    pass
                if isinstance(exc, PortalContractError):
                    reason = f"{reason} [{kind_label(exc.kind)}]"
            return _fail(job_id, reason, active)
    finally:
        if owned:
            active.close()


def _publish(portal, job: dict, conn, *, now: str | None = None) -> str:
    job_id = job["id"]
    trunk = (directory.get_trunk(job["trunk_id"], conn=conn)
             if job.get("trunk_id") is not None else None)
    deck_name = job.get("requested_deck_name") or approvals.deck_name_for(job, trunk) \
        or (build_deck_name(trunk["name"], job.get("effective_date")) if trunk else None)
    if trunk is None:
        return _fail(job_id, "the job has no valid trunk", conn)
    if not deck_name:
        return _fail(job_id, "no deck name - set an effective date first", conn)
    converted = [f for f in jobs.list_files(job_id, conn=conn) if f["role"] == "converted"]
    if not converted:
        return _fail(job_id, "no converted file to upload", conn)
    if int(job.get("activate_now") or 0):
        # Immediate activation leaves the effective_date column header in place but blank in
        # every uploaded rate row; the job's date is still used for the deck name.
        for converted_file in converted:
            _blank_effective_dates(Path(converted_file["path"]))
    expected = _expected_rows(job, converted)

    existing = portal.find_deck_id(deck_name)
    pending = operations.pending("create_deck", deck_name)
    pending_job = (pending.get("request") or {}).get("job_id") if pending else None
    resumed = False
    if existing is not None:
        if pending_job == job_id or job.get("switch_deck_id") == existing:
            deck_id = int(existing)
            resumed = True
            operations.record("create_deck", deck_name, status="done",
                              response={"id": deck_id, "recovered": True})
            deck_ownership.record(deck_id, name=deck_name, job_id=job_id,
                                  source="dashboard_resumed")
            jobs.update_job_fields(job_id, conn=conn, switch_deck_id=deck_id)
        else:
            jobs.transition(
                job_id, "needs_input", action="name_collision", actor="system",
                failure_reason=(f"deck '{deck_name}' already exists (id {existing}) - "
                                "resolve the name before retrying"),
                details={"existing_deck_id": existing}, conn=conn)
            return "needs_input"
    else:
        operations.record("create_deck", deck_name, status="pending",
                          request={"name": deck_name, "lrn_billing": True,
                                   "job_id": job_id})
        response = portal.create_rate_deck(
            deck_name, description=trunk.get("carrier_name") or trunk["name"],
            lrn_billing=True)
        operations.record("create_deck", deck_name, status="done", response=response)
        deck_id = int(response["id"])
        deck_ownership.record(deck_id, name=response.get("name") or deck_name,
                              job_id=job_id, source="dashboard")
        returned_name = str(response.get("name") or deck_name)
        publish.store_response(response, trunk_id=trunk.get("id"), trunk_name=trunk.get("name"))
        if returned_name.strip() != deck_name.strip():
            jobs.update_job_fields(job_id, conn=conn, switch_deck_id=deck_id)
            jobs.log_event(job_id, "name_mismatch", actor="system",
                           details={"requested": deck_name, "returned": returned_name,
                                    "deck_id": deck_id}, conn=conn)
            jobs.transition(
                job_id, "needs_input", action="name_mismatch", actor="system",
                failure_reason=(f"switch returned deck name '{returned_name}' instead of "
                                f"'{deck_name}'"), conn=conn)
            return "needs_input"
        jobs.update_job_fields(job_id, conn=conn, switch_deck_id=deck_id)
        jobs.log_event(job_id, "deck_created", actor="system",
                       details={"deck_id": deck_id,
                                "reload_pushed": response.get("reload_pushed")},
                       conn=conn)

    stored = _deck_rows(portal, deck_id)
    if resumed:
        if stored is None:
            return _needs_input(
                job_id,
                f"deck #{deck_id} already exists and its row count cannot be read - "
                "resolve it on the switch before retrying",
                conn, action="resume_unreadable", details={"deck_id": deck_id})
        if stored == expected:
            _warm_cache(portal, deck_id, converted)
            return _finish_uploaded(
                portal, job, job_id, deck_id, deck_name, trunk, conn,
                rows=expected, resumed=True, now=now)
        if stored > 0:
            # An import inserts rows. Uploading into a deck that already holds a different
            # number of rates would duplicate prefixes on live billing infrastructure, so stop
            # and let a human resolve the deck instead.
            return _needs_input(
                job_id,
                f"deck #{deck_id} already holds {stored:,} rate(s) but {expected:,} were "
                "expected - resolve it on the switch before retrying (nothing was uploaded "
                "to avoid duplicate rows)",
                conn, action="resume_mismatch",
                details={"deck_id": deck_id, "stored": stored, "expected": expected})
        # stored == 0: an empty deck left by the interrupted attempt - safe to upload into.

    imported_total = 0
    for converted_file in converted:
        with timing.timed("upload_rate_deck", scope="publish", job_id=job_id,
                          file=converted_file["original_name"]):
            result = portal.upload_rate_deck(deck_id, converted_file["path"])
        jobs.log_event(job_id, "upload_result", actor="system",
                       details={"file": converted_file["original_name"],
                                "result": result}, conn=conn)
        if not result.get("ok"):
            reason = (f"upload failed for {converted_file['original_name']}: "
                      f"{result.get('error') or result.get('state') or 'unknown error'}")
            kind = result.get("kind")
            if kind:
                try:
                    portal_health.note_operation_failure(
                        kind=kind, method="POST",
                        path=f"rate-decks/{deck_id}/rates/import",
                        status=result.get("status"),
                        detail=str(result.get("error") or ""), now=now)
                except Exception:  # noqa: BLE001 - health reporting is best-effort
                    pass
                reason = f"{reason} [{kind_label(kind)}]"
            return _fail(job_id, reason, conn)
        try:
            portal_health.clear_operation_failure(
                method="POST", path=f"rate-decks/{deck_id}/rates/import", now=now)
        except Exception:  # noqa: BLE001 - health reporting is best-effort
            pass
        errors = int(result.get("errors") or 0)
        if errors:
            return _fail(
                job_id,
                f"{converted_file['original_name']}: {errors:,} rate(s) rejected by the switch",
                conn)
        imported_total += int(result.get("imported") or 0)

    if imported_total != expected:
        return _fail(
            job_id,
            f"row-count mismatch: sent {expected:,} rate(s) but the switch imported "
            f"{imported_total:,}", conn)
    with timing.timed("verify_deck_rows", scope="publish", job_id=job_id):
        stored = _deck_rows(portal, deck_id)
    if stored is not None and stored != expected:
        return _fail(
            job_id,
            f"deck #{deck_id} holds {stored:,} rate(s) but {expected:,} were expected", conn)

    _warm_cache(portal, deck_id, converted)
    return _finish_uploaded(
        portal, job, job_id, deck_id, deck_name, trunk, conn,
        rows=imported_total, resumed=False, now=now, files=len(converted))


def _blank_effective_dates(path: Path) -> None:
    """Blank every ``effective_date`` value while keeping the header and exact other cells."""
    with open(path, encoding="utf-8", newline="") as handle:
        rows = list(csv.reader(handle))
    if not rows:
        raise ValueError(f"{path.name}: converted CSV is empty")
    header = rows[0]
    if "effective_date" not in header:
        raise ValueError(f"{path.name}: converted CSV has no effective_date column")
    index = header.index("effective_date")
    for row in rows[1:]:
        if len(row) > index:
            row[index] = ""
    temp = path.with_name(path.name + ".tmp")
    with open(temp, "w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerows(rows)
    os.replace(temp, path)


def _finish_uploaded(portal, job: dict, job_id: int, deck_id: int, deck_name: str,
                     trunk: dict, conn, *, rows: int, resumed: bool,
                     now: str | None = None, files: int | None = None) -> str:
    details = {"deck_id": deck_id, "rows": rows}
    if resumed:
        details["resumed"] = True
    if files is not None:
        details["files"] = files
    jobs.transition(job_id, "uploaded", action="uploaded", actor="system",
                    details=details, conn=conn)
    if int(job.get("activate_now") or 0):
        return _activate_immediately(portal, job_id, deck_id, deck_name, trunk, conn,
                                     now=now)
    mode = str(job.get("activation_mode") or "").lower()
    planned = job.get("planned_run_at")
    if mode == "scheduled" and planned:
        return _schedule_after_publish(job_id, deck_id, deck_name, trunk, conn,
                                       str(planned), replace=bool(
                                           job.get("activation_replace")),
                                       now=now)
    return "uploaded"


def _schedule_after_publish(job_id: int, deck_id: int, deck_name: str, trunk: dict,
                            conn, planned_run_at: str, *, replace: bool,
                            now: str | None = None) -> str:
    """Create the approved pending activation once the deck is verified on the switch."""
    stamp = now or db.now_utc()
    if str(planned_run_at) <= stamp:
        # Publishing finished after the planned moment: never fire a late activation silently.
        message = ("planned activation time passed while publishing - choose a new time on "
                   "the Schedule step")
        jobs.log_event(job_id, "planned_time_passed", actor="system",
                       details={"planned_run_at": planned_run_at, "deck_id": deck_id},
                       from_status="uploaded", to_status="uploaded", conn=conn)
        notify.send("job_activation_blocked",
                    f"Job #{job_id} uploaded to deck #{deck_id}, but its planned activation "
                    f"time {planned_run_at} passed while publishing. Choose a new time.",
                    job_id=job_id, details={"deck_id": deck_id,
                                            "planned_run_at": planned_run_at,
                                            "reason": message})
        return "uploaded"
    try:
        assignment_id, cancelled = assignments.schedule_job(
            job_id=job_id, deck_id=int(deck_id), deck_name=str(deck_name or ""),
            trunk_id=int(trunk["id"]), trunk_name=str(trunk.get("name") or ""),
            run_at=str(planned_run_at), replace=replace, now=stamp)
    except Exception as exc:  # noqa: BLE001 - the deck is uploaded; leave it schedulable
        jobs.log_event(job_id, "activation_schedule_blocked", actor="system",
                       details={"deck_id": deck_id, "planned_run_at": planned_run_at,
                                "error": str(exc)},
                       from_status="uploaded", to_status="uploaded", conn=conn)
        notify.send(
            "job_activation_blocked",
            f"Job #{job_id} uploaded to deck #{deck_id} but could not be scheduled for "
            f"{planned_run_at}: {exc}", job_id=job_id,
            details={"deck_id": deck_id, "planned_run_at": planned_run_at,
                     "error": str(exc)})
        return "uploaded"
    for row in cancelled:
        old_job_id = row.get("job_id")
        if old_job_id and int(old_job_id) != job_id:
            old = jobs.get_job(int(old_job_id), conn=conn)
            if old and old["status"] == "scheduled":
                jobs.transition(int(old_job_id), "uploaded",
                                action="schedule_replaced", actor="system",
                                details={"replaced_by_job": job_id}, conn=conn)
    jobs.transition(job_id, "scheduled", action="scheduled", actor="system",
                    details={"assignment_id": assignment_id, "run_at": planned_run_at,
                             "source": "approval"}, conn=conn)
    return "scheduled"


def _activate_immediately(portal, job_id: int, deck_id: int, deck_name: str,
                          trunk: dict, conn, *, now: str | None = None) -> str:
    stamp = now or db.now_utc()
    try:
        assignment_id, cancelled = assignments.schedule_job(
            job_id=job_id, deck_id=int(deck_id), deck_name=str(deck_name or ""),
            trunk_id=int(trunk["id"]), trunk_name=str(trunk.get("name") or ""),
            run_at=stamp, replace=False, now=stamp)
    except Exception as exc:  # noqa: BLE001 - deck is uploaded; leave it schedulable
        jobs.log_event(job_id, "activation_immediate_blocked", actor="system",
                       details={"deck_id": deck_id, "error": str(exc)},
                       from_status="uploaded", to_status="uploaded", conn=conn)
        notify.send(
            "job_activation_blocked",
            f"Job #{job_id} uploaded to deck #{deck_id} but could not be activated "
            f"immediately: {exc}", job_id=job_id,
            details={"deck_id": deck_id, "error": str(exc)})
        return "uploaded"
    for row in cancelled:
        old_job_id = row.get("job_id")
        if old_job_id and int(old_job_id) != job_id:
            old = jobs.get_job(int(old_job_id), conn=conn)
            if old and old["status"] == "scheduled":
                jobs.transition(int(old_job_id), "uploaded",
                                action="schedule_replaced", actor="system",
                                details={"replaced_by_job": job_id}, conn=conn)
    jobs.transition(job_id, "scheduled", action="activation_immediate",
                    actor="system",
                    details={"assignment_id": assignment_id, "run_at": stamp,
                             "immediate": True}, conn=conn)
    result = worker.run_job(portal, assignment_id, now=stamp)
    current = (jobs.get_job(job_id, conn=conn) or {}).get("status")
    if current == "active":
        return "active"
    if result and result.get("status") == assignments.DONE:
        return "active"
    return current or "scheduled"


def _warm_cache(portal, deck_id: int, converted: list[dict]) -> None:
    try:
        diff_runner.cache_converted_deck(
            int(deck_id), [item["path"] for item in converted], portal=portal)
    except Exception:  # noqa: BLE001 - cache warming is best-effort
        pass


def _expected_rows(job: dict, converted: list[dict]) -> int:
    total = 0
    for item in converted:
        count = publish._count_rows(Path(item["path"]))
        if count is None:
            return int(job.get("converted_row_count") or 0)
        total += count
    return total


def _deck_rows(portal, deck_id: int) -> int | None:
    row_count = getattr(portal, "get_deck_row_count", None)
    if callable(row_count):
        return int(row_count(deck_id))
    get_deck = getattr(portal, "get_deck", None)
    if callable(get_deck):
        return int(get_deck(deck_id).get("rate_count") or 0)
    return None


def _fail(job_id: int, reason: str, conn) -> str:
    try:
        jobs.transition(job_id, "failed", action="publish_failed", actor="system",
                        failure_reason=reason, failure_stage="publish", conn=conn)
    except Exception:  # noqa: BLE001 - the failure is already being recorded
        pass
    notify.send("job_failed", f"Job #{job_id} failed while publishing: {reason}",
                job_id=job_id, details={"reason": reason})
    return "failed"


def _needs_input(job_id: int, reason: str, conn, *, action: str = "publish_blocked",
                 details: dict | None = None) -> str:
    try:
        jobs.transition(job_id, "needs_input", action=action, actor="system",
                        failure_reason=reason, failure_stage="publish", details=details,
                        conn=conn)
    except Exception:  # noqa: BLE001 - the reason is reported either way
        pass
    notify.send("job_needs_input",
                f"Job #{job_id} needs input while publishing: {reason}",
                job_id=job_id, details={"reason": reason})
    return "needs_input"
