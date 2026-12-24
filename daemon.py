"""The continuous dashboard worker (DASHBOARD_PLAN §2.2, adapted).

One tick: heartbeat, reclaim stale work, run due deck assignments, and execute queued
commands. The web process only writes DB rows; this loop is what touches the switch.
"""
from __future__ import annotations

import datetime as dt
import json
import queue
import signal
import threading
import time

import requests

import admin_audit
import assignments
import commands
import config
import db
import deck_ownership
import diff_runner
import directory
import health
import job_publisher
import job_runner
import jobs
import notify
import portal_health
import retention
import timing
import uploads
import worker
import worker_log
from portal import Portal
from ui import console
from worker_lock import WorkerLock


class PortalSession:
    """Keep one logged-in Portal session alive across ticks (re-login happens on 401).

    ``with session() as portal`` returns the same Portal instance and never closes it; call
    ``close()`` at worker shutdown. Idle ticks never enter it, so no login happens until work.
    """

    def __init__(self, portal_factory=Portal):
        self._factory = portal_factory
        self._lock = threading.Lock()
        self._cm = None
        self._portal = None

    def __call__(self):
        return self

    def __enter__(self):
        with self._lock:
            if self._portal is None:
                cm = self._factory()
                portal = cm.__enter__()
                self._cm = cm
                self._portal = portal
            return self._portal

    def __exit__(self, *_exc):
        return False

    def close(self) -> None:
        with self._lock:
            cm = self._cm
            self._cm = None
            self._portal = None
        if cm is not None:
            try:
                cm.__exit__(None, None, None)
            except Exception:  # noqa: BLE001 - shutdown must not fail
                pass


class ConversionDispatcher:
    """Single background daemon thread for received-job conversion (so ticks stay responsive)."""

    def __init__(self, processor=None):
        self.processor = processor or job_runner.process_job
        self._queue: queue.Queue = queue.Queue()
        self._done: queue.Queue = queue.Queue()
        self._pending: set[int] = set()
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._loop, name="dumm-e-convert",
                                        daemon=True)
        self._thread.start()

    def submit(self, job_id: int, *, now: str) -> bool:
        job_id = int(job_id)
        with self._lock:
            if job_id in self._pending:
                return False
            self._pending.add(job_id)
        jobs.set_job_progress(job_id, "queued", stage="queued", position=0, total=0,
                              updated_at=now)
        self._queue.put((job_id, now, time.monotonic()))
        return True

    def _loop(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                return
            job_id, now, queued_at = item
            self._done.put(self._run_one(job_id, now, queued_at))

    def _run_one(self, job_id: int, now: str, queued_at: float | None = None) -> dict:
        if queued_at is not None:
            timing.record("queue_wait", (time.monotonic() - queued_at) * 1000.0,
                          scope="conversion", job_id=job_id)
        last_update = [0.0]

        def progress(*, stage: str, position=None, total=None):
            moment = time.monotonic()
            if (position in (0, None) or stage == "converting"
                    or moment - last_update[0] >= 2.0):
                jobs.set_job_progress(job_id, "running", stage=stage,
                                      position=position, total=total,
                                      updated_at=db.now_utc())
                last_update[0] = moment

        try:
            jobs.set_job_progress(job_id, "running", stage="preparing", position=0,
                                  total=0, updated_at=db.now_utc())
            with timing.timed("run_job", scope="conversion", job_id=job_id):
                new_status = self.processor(job_id, now=now, progress=progress)
            jobs.set_job_progress(job_id, new_status, stage="done",
                                  updated_at=db.now_utc())
            if new_status == "failed":
                job = jobs.get_job(job_id)
                reason = (job or {}).get("failure_reason")
                notify.send("job_failed",
                            f"Job #{job_id} failed during processing: "
                            f"{reason or 'processing failed'}",
                            job_id=job_id, details={"reason": reason})
            return {"id": job_id, "status": new_status}
        except Exception as exc:  # noqa: BLE001 - one bad job must not kill the dispatcher
            try:
                jobs.transition(job_id, "failed", action="process",
                                failure_reason=str(exc), failure_stage="processing")
            except Exception:  # noqa: BLE001
                pass
            jobs.set_job_progress(job_id, "failed", stage="failed", error=str(exc),
                                  updated_at=db.now_utc())
            notify.send("job_failed", f"Job #{job_id} failed during processing: {exc}",
                        job_id=job_id, details={"error": str(exc)})
            return {"id": job_id, "status": "failed", "error": str(exc)}

    def drain(self) -> list[dict]:
        out: list[dict] = []
        while True:
            try:
                item = self._done.get_nowait()
            except queue.Empty:
                break
            with self._lock:
                self._pending.discard(int(item["id"]))
            out.append(item)
        return out

    def pending(self) -> set[int]:
        with self._lock:
            return set(self._pending)

    def close(self) -> None:
        self._queue.put(None)
        self._thread.join(timeout=1.0)


class DiffDispatcher:
    """Single background thread for rate diffs so slow active-deck reads never block a tick."""

    def __init__(self, portal_factory=Portal):
        self.portal_factory = portal_factory
        self._queue: queue.Queue = queue.Queue()
        self._done: queue.Queue = queue.Queue()
        self._pending: set[int] = set()
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._loop, name="dumm-e-diff", daemon=True)
        self._thread.start()

    def submit(self, job_id: int, *, now: str) -> bool:
        job_id = int(job_id)
        with self._lock:
            if job_id in self._pending:
                return False
            self._pending.add(job_id)
        jobs.set_diff_progress(job_id, "queued", updated_at=now)
        self._queue.put((job_id, now, time.monotonic()))
        return True

    def _loop(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                return
            job_id, now, queued_at = item
            self._done.put(self._run_one(job_id, now, queued_at))

    def _run_one(self, job_id: int, now: str, queued_at: float | None = None) -> dict:
        if queued_at is not None:
            timing.record("queue_wait", (time.monotonic() - queued_at) * 1000.0,
                          scope="diff", job_id=job_id)
        last_update = [0.0]

        def on_progress(count):
            moment = time.monotonic()
            if moment - last_update[0] >= 2.0:
                jobs.set_diff_progress(job_id, "running", rows=count,
                                       updated_at=db.now_utc())
                last_update[0] = moment

        try:
            jobs.set_diff_progress(job_id, "running", rows=0, updated_at=db.now_utc())
            with timing.timed("run_diff", scope="diff", job_id=job_id):
                with self.portal_factory() as portal:
                    summary = diff_runner.compute_diff(portal, job_id, now=now,
                                                       progress=on_progress)
            counts = summary.get("counts") or {}
            status = "unavailable" if counts.get("unavailable") else "computed"
            jobs.set_diff_progress(
                job_id, status, rows=counts.get("active_prefix_count"),
                error=counts.get("error"), updated_at=db.now_utc())
            result = {"id": job_id, "status": status}
            if counts.get("error"):
                result["error"] = counts.get("error")
            return result
        except Exception as exc:  # noqa: BLE001 - one bad diff must not kill the dispatcher
            jobs.set_diff_progress(job_id, "failed", error=str(exc), updated_at=db.now_utc())
            return {"id": job_id, "status": "failed", "error": str(exc)}

    def drain(self) -> list[dict]:
        out: list[dict] = []
        while True:
            try:
                item = self._done.get_nowait()
            except queue.Empty:
                break
            with self._lock:
                self._pending.discard(int(item["id"]))
            out.append(item)
        return out

    def pending(self) -> set[int]:
        with self._lock:
            return set(self._pending)

    def close(self) -> None:
        self._queue.put(None)
        self._thread.join(timeout=1.0)


class NotificationDispatcher:
    """Background delivery/retry thread for the notification outbox."""

    def __init__(self, deliver=None, interval: float | None = None):
        self.deliver = deliver or notify.deliver_pending
        seconds = (config.NOTIFY_DISPATCH_INTERVAL_SECONDS if interval is None else interval)
        self.interval = max(0.01, float(seconds))
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="dumm-e-notify", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.deliver()
            except Exception:  # noqa: BLE001 - delivery failures must not kill the loop
                pass
            if self._stop.wait(self.interval):
                break

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=1.0)


def cleanup_stale_worker_state(now: str | None = None) -> dict:
    """Clear progress marks left by a killed worker and reclaim its running commands."""
    stamp = now or db.now_utc()
    cleared = jobs.clear_in_progress_marks()
    try:
        deck_ownership.backfill_from_operations()
    except Exception:  # noqa: BLE001 - ownership backfill must never block worker startup
        pass
    try:
        directory.repair_trunk_billing_cycles()
    except Exception:  # noqa: BLE001 - cycle repair must never block worker startup
        pass
    conn = db.connect()
    try:
        reclaimed = commands.reclaim_stale(stamp, stale_after_minutes=0, conn=conn)
    finally:
        conn.close()
    try:
        pending_cleaned = uploads.cleanup_pending_uploads()
    except Exception:  # noqa: BLE001 - staging cleanup must never block startup
        pending_cleaned = 0
    worker_log.emit("worker_started", cleared_progress=cleared,
                    reclaimed_commands=reclaimed,
                    pending_uploads_cleaned=pending_cleaned)
    return {"cleared_progress": cleared, "reclaimed_commands": reclaimed,
            "pending_uploads_cleaned": pending_cleaned}


def tick(portal_factory=Portal, now: str | None = None, diff_manager=None,
         conversion_manager=None) -> dict:
    """Run one worker iteration and return what happened (used by the loop and tests)."""
    stamp = now or db.now_utc()
    health.write_heartbeat(stamp)

    report: dict = {"heartbeat": stamp, "assignments": [], "commands": [], "jobs": [],
                    "diffs": [], "publishes": [], "overdue": []}
    try:
        # Once a task is finished its large per-prefix diff rows are no longer needed for a
        # decision; keep the summary and age the detail out. An empty pass is one cheap query.
        jobs.prune_expired_diff_details(now=stamp)
    except Exception:  # noqa: BLE001 - retention must never stop the worker tick
        pass
    try:
        # Finished tasks keep archived files only for a short review window; the task row,
        # summary and audit history stay. Shared files and non-terminal tasks are never touched.
        retention.cleanup_terminal_files(dry_run=False)
    except Exception:  # noqa: BLE001 - retention must never stop the worker tick
        pass
    if diff_manager is not None:
        report["diffs"].extend(diff_manager.drain())
    if conversion_manager is not None:
        report["jobs"].extend(conversion_manager.drain())

    try:
        report["overdue"] = worker.notify_overdue_assignments(stamp)
    except Exception as exc:  # noqa: BLE001 - an overdue check must never stop the tick
        worker_log.emit("overdue_check_failed", level="warn", error=str(exc))

    received_jobs = jobs.list_jobs(status="received")
    if conversion_manager is not None and received_jobs:
        for job in received_jobs:
            conversion_manager.submit(job["id"], now=stamp)
    elif conversion_manager is None:
        for job in received_jobs:
            try:
                new_status = job_runner.process_job(job["id"], now=stamp)
                report["jobs"].append({"id": job["id"], "status": new_status})
                if new_status == "failed":
                    reason = (jobs.get_job(job["id"]) or {}).get("failure_reason")
                    notify.send("job_failed", f"Job #{job['id']} failed during processing: "
                                              f"{reason or 'processing failed'}",
                                job_id=job["id"], details={"reason": reason})
            except Exception as exc:  # noqa: BLE001 - one bad job must not stop the tick
                try:
                    jobs.transition(job["id"], "failed", action="process",
                                    failure_reason=str(exc), failure_stage="processing")
                    status = "failed"
                except Exception:  # noqa: BLE001
                    status = "failed"
                report["jobs"].append({"id": job["id"], "status": status,
                                       "error": str(exc)})
                notify.send("job_failed", f"Job #{job['id']} failed during processing: {exc}",
                            job_id=job["id"], details={"error": str(exc)})

    now_moment = _parse_stamp(stamp)
    diff_jobs = []
    for job in jobs.list_jobs(status="ready_for_review"):
        files = jobs.list_files(job["id"])
        if jobs.reprocess_needed(job, files):
            continue
        summary = jobs.get_diff_summary(job["id"])
        if summary is None or _diff_retry_due(summary, now_moment):
            diff_jobs.append(job)
    if diff_manager is not None and diff_jobs:
        for job in diff_jobs:
            if diff_manager.submit(job["id"], now=stamp):
                report["diffs"].append({"id": job["id"], "status": "queued"})
        diff_jobs = []
    approved_jobs = jobs.list_jobs(status="approved")

    conn = assignments.connect()
    try:
        assignments.reclaim_stale(stamp, stale_after_minutes=config.ASSIGN_STALE_MINUTES,
                                  conn=conn)
        due_jobs = assignments.due(stamp, conn=conn)
    finally:
        conn.close()

    cmd_conn = db.connect()
    try:
        commands.reclaim_stale(stamp, conn=cmd_conn)
        has_commands = bool(commands.list_all(status=commands.PENDING, conn=cmd_conn))
    finally:
        cmd_conn.close()

    prechecks = portal_health.precheck_due(stamp)
    probe_due = portal_health.is_due(stamp) or bool(prechecks)
    status_before = portal_health.current_status()
    has_portal_work = bool(due_jobs or has_commands or diff_jobs or approved_jobs)
    if has_portal_work and portal_health.blocks_mutations(status_before) and not probe_due:
        report["portal_blocked"] = True
        _emit_events(report)
        return report
    if not has_portal_work and not probe_due:
        _emit_events(report)
        return report

    probe_completed = False
    try:
        with portal_factory() as portal:
            if probe_due:
                outcome = portal_health.run_probe(portal, now=stamp)
                report["portal_health"] = outcome
                portal_health.mark_prechecks(prechecks, now=stamp)
                probe_completed = True
            current_health = (report["portal_health"].get("status")
                              if probe_due else portal_health.current_status())
            if portal_health.blocks_mutations(current_health):
                report["portal_blocked"] = True
            else:
                if due_jobs:
                    report["assignments"] = worker.run_due(portal, now=stamp)
                while not portal_health.blocks_mutations():
                    cmd = commands.claim_next(stamp)
                    if cmd is None:
                        break
                    report["commands"].append(_execute_command(portal, cmd, stamp))
                for job in diff_jobs:
                    if portal_health.blocks_mutations():
                        break
                    try:
                        summary = diff_runner.compute_diff(portal, job["id"], now=stamp)
                        status = ("unavailable" if summary["counts"].get("unavailable")
                                  else "computed")
                        report["diffs"].append({"id": job["id"], "status": status})
                    except Exception as exc:  # noqa: BLE001 - one bad diff must not stop the tick
                        report["diffs"].append({"id": job["id"], "status": "failed",
                                                "error": str(exc)})
                for job in approved_jobs:
                    if portal_health.blocks_mutations():
                        break
                    try:
                        status = job_publisher.publish_job(portal, job["id"], now=stamp)
                        report["publishes"].append({"id": job["id"], "status": status})
                    except Exception as exc:  # noqa: BLE001 - one bad publish must not stop the tick
                        report["publishes"].append({"id": job["id"], "status": "failed",
                                                    "error": str(exc)})
                if portal_health.blocks_mutations():
                    report["portal_blocked"] = True
    except Exception as exc:  # noqa: BLE001 - classify a canary login failure, then decide
        if probe_due and not probe_completed:
            outcome = portal_health.record_probe_exception(exc, now=stamp)
            report["portal_health"] = outcome
            portal_health.mark_prechecks(prechecks, now=stamp)
            if portal_health.blocks_mutations(outcome.get("status")):
                report["portal_blocked"] = True
            _emit_events(report)
            return report
        raise
    _emit_events(report)
    return report


def _parse_stamp(stamp: str) -> dt.datetime:
    return dt.datetime.strptime(stamp, config.UTC_FORMAT).replace(tzinfo=dt.timezone.utc)


def _diff_retry_due(summary: dict, now_moment: dt.datetime) -> bool:
    """Whether a previously unavailable diff should be attempted again automatically."""
    counts = summary.get("counts") or {}
    if not counts.get("unavailable"):
        return False
    if int(counts.get("attempts", 1)) >= int(config.DIFF_RETRY_ATTEMPTS):
        return False
    computed = summary.get("computed_at")
    try:
        when = _parse_stamp(str(computed))
    except (TypeError, ValueError):
        return True
    return (now_moment - when).total_seconds() >= int(config.DIFF_RETRY_SECONDS)


def _emit_events(report: dict) -> None:
    """Write structured JSONL records for everything this tick touched."""
    for item in report.get("jobs") or []:
        failed = item.get("status") == "failed"
        worker_log.emit("job_processed", level="error" if failed else "info",
                        job_id=item.get("id"), status=item.get("status"),
                        error=item.get("error"))
    for item in report.get("diffs") or []:
        worker_log.emit("job_diff",
                        level="error" if item.get("status") == "failed" else "info",
                        job_id=item.get("id"), status=item.get("status"),
                        error=item.get("error"))
    for item in report.get("publishes") or []:
        worker_log.emit("job_publish",
                        level="error" if item.get("status") == "failed" else "info",
                        job_id=item.get("id"), status=item.get("status"),
                        error=item.get("error"))
    for item in report.get("commands") or []:
        result = item.get("result") if isinstance(item.get("result"), dict) else {}
        failed = item.get("status") == commands.FAILED
        worker_log.emit("command", level="error" if failed else "info",
                        job_id=item.get("job_id"), command_id=item.get("id"),
                        kind=item.get("kind"), status=item.get("status"),
                        error=result.get("error"))
    for item in report.get("overdue") or []:
        worker_log.emit("activation_overdue", level="warn",
                        job_id=item.get("dashboard_job_id"),
                        assignment_id=item.get("assignment_id"),
                        deck_id=item.get("deck_id"), trunk_id=item.get("trunk_id"),
                        run_at=item.get("run_at"), status=item.get("status"))
    for item in report.get("assignments") or []:
        failed = item.get("status") != assignments.DONE
        worker_log.emit("assignment", level="error" if failed else "info",
                        job_id=item.get("dashboard_job_id"),
                        assignment_id=item.get("job_id"), deck_id=item.get("deck_id"),
                        trunk_id=item.get("trunk_id"), status=item.get("status"),
                        error=item.get("error"), missed=item.get("missed"))
    portal_report = report.get("portal_health")
    if portal_report:
        status = portal_report.get("status")
        level = {"broken": "error", "degraded": "warn"}.get(status, "info")
        worker_log.emit(
            "portal_health", level=level, status=status,
            previous_status=portal_report.get("previous_status"),
            notified=portal_report.get("notified"),
            failing=[check.get("name") for check in portal_report.get("failing") or []])


def _execute_command(portal, cmd: dict, now: str) -> dict:
    """Run one claimed command and record its outcome; never raises."""
    kind = cmd["kind"]
    try:
        payload = json.loads(cmd["payload_json"]) if cmd.get("payload_json") else {}
        if kind == "sync_trunks":
            result = directory.sync_trunks(portal, now=now)
            commands.finish(cmd["id"], commands.DONE, result=result, now=now)
            return {"id": cmd["id"], "kind": kind, "status": commands.DONE,
                    "result": result}
        if kind == "discard_task":
            try:
                result = _discard_task(portal, payload, cmd, now)
            except Exception as exc:
                notify.send(
                    "task_discard_failed",
                    f"Discard failed for task #{payload.get('job_id') or cmd.get('job_id')}: "
                    f"{exc}",
                    job_id=payload.get("job_id") or cmd.get("job_id"),
                    details={"error": str(exc)})
                raise
            commands.finish(cmd["id"], commands.DONE, result=result, now=now)
            return {"id": cmd["id"], "kind": kind, "job_id": payload.get("job_id"),
                    "status": commands.DONE, "result": result}
        if kind == "rollback":
            if payload.get("job_id") is not None:
                job_id = int(payload["job_id"])
                job = jobs.get_job(job_id)
                if job is None:
                    raise ValueError(f"job {job_id} not found")
                if job["status"] != "active":
                    raise ValueError(f"job is {job['status']} and cannot be rolled back")
                assignment_id = _assignment_for_job(job)
                if assignment_id is None:
                    raise ValueError("no completed assignment recorded for this job")
                outcome = worker.rollback_job(portal, assignment_id, now=now)
                ok = bool(outcome.get("rolled_back"))
                if ok:
                    jobs.transition(
                        job_id, "rolled_back", action="rolled_back",
                        actor=cmd.get("requested_by") or "operator",
                        details={"reason": payload.get("reason"),
                                 "deck_id": outcome.get("deck_id"),
                                 "restored_deck_id": outcome.get("restored_deck_id"),
                                 "deck_deleted": outcome.get("deck_deleted"),
                                 "deck_delete_skipped": outcome.get("deck_delete_skipped"),
                                 "deck_delete_error": outcome.get("deck_delete_error")})
                    outcome["job_status"] = "rolled_back"
                commands.finish(cmd["id"], commands.DONE if ok else commands.FAILED,
                                result=outcome, now=now)
                return {"id": cmd["id"], "kind": kind, "job_id": payload.get("job_id"),
                        "status": commands.DONE if ok else commands.FAILED,
                        "result": outcome}
            assignment_id = payload.get("assignment_id")
            if assignment_id is None:
                raise ValueError("rollback command needs assignment_id or job_id")
            outcome = worker.rollback_job(portal, int(assignment_id), now=now)
            ok = bool(outcome.get("rolled_back"))
            commands.finish(cmd["id"], commands.DONE if ok else commands.FAILED,
                            result=outcome, now=now)
            return {"id": cmd["id"], "kind": kind, "status": commands.DONE if ok
                    else commands.FAILED, "result": outcome}
        raise ValueError(f"unknown command kind: {kind}")
    except Exception as exc:  # noqa: BLE001 - a command failure must not kill the tick
        failure = {"error": str(exc)}
        try:
            commands.finish(cmd["id"], commands.FAILED, result=failure, now=now)
        except Exception:  # noqa: BLE001 - the DB may be the reason it failed
            pass
        return {"id": cmd["id"], "kind": kind, "status": commands.FAILED,
                "result": failure}


def _discard_task(portal, payload: dict, cmd: dict, now: str) -> dict:
    """Worker side of Discard task: remove unactivated deck safely then delete local task."""
    job_id = payload.get("job_id") or cmd.get("job_id")
    if job_id is None:
        raise ValueError("discard_task needs job_id")
    job_id = int(job_id)
    job = jobs.get_job(job_id)
    if job is None:
        return {"job_id": job_id, "already_deleted": True}
    if job["status"] not in jobs.DISCARDABLE_STATUSES:
        raise ValueError(f"task {job_id} is {job['status']} and cannot be discarded")
    running = [row for row in assignments.list_all()
               if row.get("job_id") == job_id and row["status"] == assignments.RUNNING]
    if running:
        raise ValueError("an activation is running for this task - wait for it to finish or "
                         "roll back first")
    pending = [row for row in assignments.list_all()
               if row.get("job_id") == job_id and row["status"] == assignments.PENDING]
    for row in pending:
        if not assignments.cancel(int(row["id"])):
            raise ValueError("could not cancel the pending schedule for this task")
    deck_id = job.get("switch_deck_id")
    if deck_id is None:
        deck_id = payload.get("deck_id")
    if deck_id is not None:
        deletion = worker._delete_rolled_back_deck(portal, int(deck_id))
    else:
        deletion = {"deck_deleted": False,
                    "deck_delete_skipped": "no deck id recorded",
                    "deck_delete_error": None}
    if deletion.get("deck_delete_error"):
        try:
            jobs.log_event(job_id, "discard_failed", actor="system",
                           details={"deck_id": deck_id,
                                    "error": deletion["deck_delete_error"]},
                           from_status=job["status"], to_status=job["status"])
        except Exception:  # noqa: BLE001 - the failure is reported by the command
            pass
        raise RuntimeError(f"could not delete switch deck #{deck_id}: "
                           f"{deletion['deck_delete_error']}")
    files = jobs.delete_job_rows(job_id)
    removed = uploads.cleanup_archived_files([item.get("path") for item in files])
    actor = cmd.get("requested_by") or "operator"
    admin_audit.emit(
        "task_discarded", actor=actor, target_type="job", target_id=job_id,
        job_id=job_id, from_status=job["status"], deck_id=deck_id,
        deck_deleted=deletion.get("deck_deleted"),
        deck_delete_skipped=deletion.get("deck_delete_skipped"),
        archived_files=len(removed), files=len(files))
    if deletion.get("deck_delete_skipped"):
        notify.send(
            "task_discard_warning",
            f"Task #{job_id} discarded, but deck #{deck_id} was kept: "
            f"{deletion['deck_delete_skipped']}",
            job_id=job_id,
            details={"deck_id": deck_id,
                     "reason": deletion["deck_delete_skipped"]})
    return {"job_id": job_id, "discarded": True, "deck_id": deck_id,
            "deck_deleted": deletion.get("deck_deleted"),
            "deck_delete_skipped": deletion.get("deck_delete_skipped"),
            "deck_delete_error": deletion.get("deck_delete_error")}


def _assignment_for_job(job: dict) -> int | None:
    """The completed, not-yet-rolled-back assignment that activated this job."""
    candidates = [
        row for row in assignments.list_all()
        if row.get("job_id") == job["id"]
        and row["status"] == assignments.DONE
        and not row.get("rolled_back_at")
    ]
    if not candidates:
        candidates = [
            row for row in assignments.list_all()
            if row.get("deck_id") == job.get("switch_deck_id")
            and row.get("trunk_id") == job.get("trunk_id")
            and row["status"] == assignments.DONE
            and not row.get("rolled_back_at")
        ]
    if not candidates:
        return None
    return int(max(candidates, key=lambda row: row["id"])["id"])


def ping_healthcheck(url: str | None = None, *, timeout: int | None = None) -> bool:
    """Send one best-effort GET to the external heartbeat URL; never raises."""
    target = str(url if url is not None else config.HEALTHCHECK_PING_URL or "").strip()
    if not target:
        return False
    try:
        response = requests.get(
            target, timeout=timeout if timeout is not None else config.HEALTHCHECK_TIMEOUT_SECONDS)
        return 200 <= int(response.status_code) < 400
    except Exception:  # noqa: BLE001 - external monitoring must never affect worker work
        return False


def _healthcheck_loop(url: str, interval: float, timeout: int,
                      stop_event: threading.Event) -> None:
    while not stop_event.is_set():
        ping_healthcheck(url, timeout=timeout)
        if stop_event.wait(max(1.0, float(interval))):
            return


def run_forever(*, interval: int | None = None, portal_factory=Portal,
                stop=None, now_fn=None) -> int:
    """Tick until ``stop`` is set (default: SIGTERM/SIGINT). Logs only activity and errors."""
    config.ensure_directories()
    seconds = config.WORKER_TICK_SECONDS if interval is None else interval
    lock = WorkerLock(config.WORKER_LOCK)
    if not lock.acquire():
        console.error("another Dumm-E worker is already running (worker.lock is held)")
        return 2
    stop_event = stop or threading.Event()
    restore = _install_signal_handlers(stop_event)
    main_session = PortalSession(portal_factory=portal_factory)
    diff_session = PortalSession(portal_factory=portal_factory)
    dispatcher = DiffDispatcher(portal_factory=diff_session)
    conversion_manager = ConversionDispatcher()
    notification_dispatcher = NotificationDispatcher() if notify.enabled() else None
    healthcheck_thread = None
    if str(config.HEALTHCHECK_PING_URL or "").strip():
        healthcheck_thread = threading.Thread(
            target=_healthcheck_loop,
            args=(config.HEALTHCHECK_PING_URL, config.HEALTHCHECK_INTERVAL_SECONDS,
                  config.HEALTHCHECK_TIMEOUT_SECONDS, stop_event),
            name="dumm-e-healthcheck", daemon=True)
        healthcheck_thread.start()
    cleanup_stale_worker_state()
    try:
        while not stop_event.is_set():
            stamp = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            try:
                started = time.perf_counter()
                report = tick(portal_factory=main_session,
                              now=now_fn() if now_fn else None,
                              diff_manager=dispatcher,
                              conversion_manager=conversion_manager)
                if any(report.get(key) for key in
                       ("jobs", "diffs", "publishes", "commands", "assignments")):
                    timing.record("tick", (time.perf_counter() - started) * 1000.0,
                                  scope="worker")
                _log_report(report, stamp)
            except KeyboardInterrupt:
                break
            except Exception as exc:  # noqa: BLE001 - one bad tick must not end the worker
                console.line(f"{stamp}  failed  {exc}")
                worker_log.emit("tick_failed", level="error", error=str(exc))
                notify.send("worker_error", f"Worker tick failed: {exc}",
                            details={"error": str(exc)},
                            dedupe_key="worker_error", cooldown_seconds=900)
            if stop_event.wait(seconds):
                break
    finally:
        if healthcheck_thread is not None and hasattr(stop_event, "set"):
            stop_event.set()
        dispatcher.close()
        conversion_manager.close()
        if notification_dispatcher is not None:
            notification_dispatcher.close()
        main_session.close()
        diff_session.close()
        if restore is not None:
            restore()
        lock.release()
    return 0


def _log_report(report: dict, stamp: str) -> None:
    parts: list[str] = []
    jobs_run = report.get("jobs") or []
    if jobs_run:
        ok = sum(1 for item in jobs_run if item.get("status") != "failed")
        bad = len(jobs_run) - ok
        parts.append(f"{ok} job(s) processed" + (f", {bad} failed" if bad else ""))
    assignments_done = report.get("assignments") or []
    if assignments_done:
        done = sum(1 for item in assignments_done if item.get("status") == assignments.DONE)
        failed = len(assignments_done) - done
        parts.append(f"{done} assigned" + (f", {failed} failed" if failed else ""))
    diffs_run = report.get("diffs") or []
    if diffs_run:
        failed = sum(1 for item in diffs_run if item.get("status") == "failed")
        parts.append(f"{len(diffs_run)} diff(s)" + (f" ({failed} failed)" if failed else ""))
    publishes = report.get("publishes") or []
    if publishes:
        published = sum(1 for item in publishes if item.get("status") == "uploaded")
        parts.append(f"{published} published")
    commands_run = report.get("commands") or []
    if commands_run:
        ok = sum(1 for item in commands_run if item.get("status") == commands.DONE)
        bad = len(commands_run) - ok
        parts.append(f"{len(commands_run)} command(s)"
                     + (f" ({bad} failed)" if bad else ""))
    portal_report = report.get("portal_health") or {}
    if (portal_report and portal_report.get("status")
            and portal_report.get("status") != portal_report.get("previous_status")):
        parts.append(f"portal API {portal_report.get('status')}")
    if not parts:
        return                       # quiet idle ticks do not spam the log
    console.line(f"{stamp}  ran  {', '.join(parts)}")
    for item in jobs_run:
        if item.get("error"):
            console.line(f"{stamp}    job {item.get('id')} failed: {item.get('error')}")
    for item in assignments_done:
        if item.get("status") != assignments.DONE:
            console.line(f"{stamp}    deck {item.get('deck_id')} -> "
                         f"'{item.get('trunk_name')}': {console.reason(item.get('error'))}")
    for item in commands_run:
        if item.get("status") == commands.FAILED:
            detail = (item.get("result") or {}).get("error") or item.get("result")
            console.line(f"{stamp}    command {item.get('kind')} failed: {detail}")


def _install_signal_handlers(stop_event):
    """Route SIGTERM/SIGINT to the stop event; ``None`` when not in the main thread."""
    if threading.current_thread() is not threading.main_thread():
        return None
    previous = {}

    def handler(_signum, _frame):
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            previous[sig] = signal.getsignal(sig)
            signal.signal(sig, handler)
        except (ValueError, OSError):
            return None

    def restore():
        for sig, old in previous.items():
            try:
                signal.signal(sig, old)
            except (ValueError, OSError):
                pass

    return restore
