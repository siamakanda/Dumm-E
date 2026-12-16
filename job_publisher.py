"""Worker-side publishing of an approved dashboard job: create deck -> upload -> verify (D4/M4).

Never called from the web process. Safe to resume: a pending create intent + a deck of that name
is reused; an already-complete deck row count skips re-uploading.
"""
from __future__ import annotations

from pathlib import Path

import approvals
import db
import diff_runner
import directory
import jobs
import notify
import operations
import publish
import timing
from domain import build_deck_name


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
                return _publish(portal, job, active)
        except Exception as exc:  # noqa: BLE001 - report the failure, never crash the tick
            return _fail(job_id, str(exc), active)
    finally:
        if owned:
            active.close()


def _publish(portal, job: dict, conn) -> str:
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
    if resumed and stored is not None and stored == expected:
        _warm_cache(portal, deck_id, converted)
        jobs.transition(job_id, "uploaded", action="uploaded", actor="system",
                        details={"deck_id": deck_id, "rows": expected, "resumed": True},
                        conn=conn)
        return "uploaded"

    imported_total = 0
    for converted_file in converted:
        with timing.timed("upload_rate_deck", scope="publish", job_id=job_id,
                          file=converted_file["original_name"]):
            result = portal.upload_rate_deck(deck_id, converted_file["path"])
        jobs.log_event(job_id, "upload_result", actor="system",
                       details={"file": converted_file["original_name"],
                                "result": result}, conn=conn)
        if not result.get("ok"):
            return _fail(
                job_id,
                f"upload failed for {converted_file['original_name']}: "
                f"{result.get('error') or result.get('state') or 'unknown error'}", conn)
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
    jobs.transition(job_id, "uploaded", action="uploaded", actor="system",
                    details={"deck_id": deck_id, "rows": imported_total,
                             "files": len(converted)}, conn=conn)
    return "uploaded"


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
                        failure_reason=reason, conn=conn)
    except Exception:  # noqa: BLE001 - the failure is already being recorded
        pass
    notify.send("job_failed", f"Job #{job_id} failed while publishing: {reason}",
                job_id=job_id, details={"reason": reason})
    return "failed"
