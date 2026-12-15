"""The continuous dashboard worker (DASHBOARD_PLAN §2.2, adapted).

One tick: heartbeat, reclaim stale work, run due deck assignments, and execute queued
commands. The web process only writes DB rows; this loop is what touches the switch.
"""
from __future__ import annotations

import datetime as dt
import json
import signal
import threading

import assignments
import commands
import config
import db
import diff_runner
import directory
import health
import job_publisher
import job_runner
import jobs
import notify
import worker
import worker_log
from portal import Portal
from ui import console


def tick(portal_factory=Portal, now: str | None = None) -> dict:
    """Run one worker iteration and return what happened (used by the loop and tests)."""
    stamp = now or db.now_utc()
    health.write_heartbeat(stamp)

    report: dict = {"heartbeat": stamp, "assignments": [], "commands": [], "jobs": [],
                    "diffs": [], "publishes": []}

    for job in jobs.list_jobs(status="received"):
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
                                failure_reason=str(exc))
                status = "failed"
            except Exception:  # noqa: BLE001
                status = "failed"
            report["jobs"].append({"id": job["id"], "status": status, "error": str(exc)})
            notify.send("job_failed", f"Job #{job['id']} failed during processing: {exc}",
                        job_id=job["id"], details={"error": str(exc)})

    now_moment = _parse_stamp(stamp)
    diff_jobs = []
    for job in jobs.list_jobs(status="ready_for_review"):
        summary = jobs.get_diff_summary(job["id"])
        if summary is None or _diff_retry_due(summary, now_moment):
            diff_jobs.append(job)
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

    if not due_jobs and not has_commands and not diff_jobs and not approved_jobs:
        _emit_events(report)
        return report

    with portal_factory() as portal:
        if due_jobs:
            report["assignments"] = worker.run_due(portal, now=stamp)
        while True:
            cmd = commands.claim_next(stamp)
            if cmd is None:
                break
            report["commands"].append(_execute_command(portal, cmd, stamp))
        for job in diff_jobs:
            try:
                summary = diff_runner.compute_diff(portal, job["id"], now=stamp)
                status = ("unavailable" if summary["counts"].get("unavailable")
                          else "computed")
                report["diffs"].append({"id": job["id"], "status": status})
            except Exception as exc:  # noqa: BLE001 - one bad diff must not stop the tick
                report["diffs"].append({"id": job["id"], "status": "failed",
                                        "error": str(exc)})
        for job in approved_jobs:
            try:
                status = job_publisher.publish_job(portal, job["id"], now=stamp)
                report["publishes"].append({"id": job["id"], "status": status})
            except Exception as exc:  # noqa: BLE001 - one bad publish must not stop the tick
                report["publishes"].append({"id": job["id"], "status": "failed",
                                            "error": str(exc)})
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
    for item in report.get("assignments") or []:
        failed = item.get("status") != assignments.DONE
        worker_log.emit("assignment", level="error" if failed else "info",
                        job_id=item.get("dashboard_job_id"),
                        assignment_id=item.get("job_id"), deck_id=item.get("deck_id"),
                        trunk_id=item.get("trunk_id"), status=item.get("status"),
                        error=item.get("error"), missed=item.get("missed"))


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
                                 "restored_deck_id": outcome.get("restored_deck_id")})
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


def run_forever(*, interval: int | None = None, portal_factory=Portal,
                stop=None, now_fn=None) -> int:
    """Tick until ``stop`` is set (default: SIGTERM/SIGINT). Logs only activity and errors."""
    seconds = config.WORKER_TICK_SECONDS if interval is None else interval
    stop_event = stop or threading.Event()
    restore = _install_signal_handlers(stop_event)
    try:
        while not stop_event.is_set():
            stamp = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            try:
                report = tick(portal_factory=portal_factory,
                              now=now_fn() if now_fn else None)
                _log_report(report, stamp)
            except KeyboardInterrupt:
                break
            except Exception as exc:  # noqa: BLE001 - one bad tick must not end the worker
                console.line(f"{stamp}  failed  {exc}")
                worker_log.emit("tick_failed", level="error", error=str(exc))
                notify.send("worker_error", f"Worker tick failed: {exc}",
                            details={"error": str(exc)})
            if stop_event.wait(seconds):
                break
    finally:
        if restore is not None:
            restore()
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
