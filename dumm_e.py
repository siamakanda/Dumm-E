"""Dumm-E CLI: convert carrier rate decks and upload them to the switch portal.

Flow: pick file(s) from inbox/ (or the paths given) -> pick trunk -> convert to the SBC
template -> validate -> create a rate deck -> upload the converted CSV(s).

Converted files are written to inbox/converted/. The run goes straight through to upload;
only a validation error or an existing deck name stops it.
Usage:
    python dumm_e.py
    python dumm_e.py --trunk "BTCL TNT TRUNK"
    python dumm_e.py DECK1.csv DECK2.csv --trunk "BTCL TNT TRUNK"
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import requests

import config
import panel
import scheduler
import session_lock
import setup_check
import state
import worker_check
import worker_schedule
from scheduling import ask_for_instant, schedule_after_upload
from worker import report_results, report_rollback, rollback_job, run_due
from dates import display_local, display_utc, require_date, require_time, to_iso
from domain import (Cancelled, MissingInput, UnknownLayout, build_deck_name,
                    parse_billing_cycle)
from inputs import resolve_inputs, scan_folder
import assignments
from portal import Portal
from prompting import ask_choice, ask_confirm, ask_many, make_ask as _make_ask
from publish import PublishResult, publish
from trunks import choose_trunk
from ui import APP_NAME, APP_VERSION, INDENT, console

__all__ = ["main", "Portal", "_make_ask"]


def convert_files(*args, **kwargs):
    """Load the pandas-backed pipeline only when a conversion actually starts.

    Keeping this as a thin wrapper preserves the patch point tests use while letting
    ``--version``, ``--status`` and the queue commands start without importing pandas.
    """
    from pipeline import convert_files as _convert_files

    return _convert_files(*args, **kwargs)


def _has_errors(issues) -> bool:
    return any(issue.level == "error" for issue in issues)


MENU: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Convert & Upload Ratedeck", ("convert",)),
    # One screen for "what is on the switch": the decks we created and what each trunk points at.
    ("What's Live", ("live",)),
    ("Scheduled Assignments", ("assignments",)),
    ("Run Due Assignments", ("run_due",)),
    ("Worker Settings", ("worker",)),
    ("Open Folders", ("folders",)),
    ("Quit", ("quit",)),
)


CONVERT_MENU: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Convert all inbox files", ("convert", "inbox")),
    ("Choose which inbox files...", ("convert", "select")),
    ("Choose files from another folder...", ("convert", "files")),
    ("Back", ("back",)),
)

ASSIGNMENTS_MENU: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("View / cancel pending", ("assignments", "manage")),
    ("Export run log (CSV)", ("assignments", "export")),
    ("Back", ("back",)),
)

WORKER_MENU: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Set Run Interval", ("worker", "interval")),
    ("Test Worker", ("worker", "test")),
    ("Install Worker", ("worker", "install")),
    ("Remove Worker", ("worker", "remove")),
    ("Back", ("back",)),
)

FOLDERS_MENU: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Inbox", ("folders", "inbox")),
    ("Converted decks", ("folders", "converted")),
    ("Uploaded originals", ("folders", "processed")),
    ("Logs", ("folders", "logs")),
    ("Back", ("back",)),
)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)

    if args.version:
        # Plain and bare, so it is usable in a script: no banner, no colour, just the version.
        print(f"{APP_NAME} {APP_VERSION}")
        return 0

    if args.hash_password:
        return _hash_password()

    if args.status:
        # A monitoring probe: plain lines (or JSON), no banner, no prompt, no portal login.
        return _status(as_json=args.json)

    if args.backup_db:
        return _backup_db()

    if args.verify_backup:
        return _verify_backup(args.verify_backup)

    if args.verify_latest_backup:
        return _verify_latest_backup()

    if args.restore_db:
        return _restore_db(args.restore_db, confirmed=args.yes, force=args.force)

    if args.cleanup_archive:
        return _cleanup_archive(apply=args.yes)

    if args.prune_decks:
        return _prune_decks(apply=args.yes)

    if args.timing_report:
        return _timing_report()

    if args.check_portal:
        return _check_portal(trunk=args.trunk, include_export=args.check_portal_export)

    if args.self_test:
        return _self_test()

    if args.tray:
        from tray import run as run_tray

        return run_tray()

    ask = _make_ask()

    if args.menu or _wants_menu(argv):
        return _menu(ask)

    if args.run_scheduled:
        # The worker is headless: its output is a log somebody reads hours later, so every run
        # gets one timestamped line instead of another banner. Without this, `logs/scheduler.log`
        # is a wall of identical boxes with no way to tell when anything happened.
        return _run_scheduled_logged()

    if args.worker:
        from daemon import run_forever

        return run_forever()

    console.banner("carrier rate deck converter")
    try:
        if _needs_setup(args):
            return 2
        return _dispatch(args, ask)
    except Cancelled:
        # ESC at a prompt is a normal abort in a direct CLI run. The menu already catches
        # Cancelled per action; this is the equivalent for `python dumm_e.py file.csv`.
        console.blank()
        console.error("cancelled")
        return 130
    except (MissingInput, UnknownLayout, ValueError, OSError,
            RuntimeError, sqlite3.Error, requests.RequestException) as exc:
        console.blank()
        console.error(str(exc))
        return 2
    except KeyboardInterrupt:
        console.blank()
        console.error("cancelled")
        return 130


def _backup_db() -> int:
    import backup
    import notify

    try:
        path = backup.backup_database()
        audit_path = backup.backup_audit_files()
    except (OSError, ValueError, sqlite3.Error) as exc:
        notify.send("backup_failed", f"Database backup failed: {exc}",
                    details={"error": str(exc)})
        console.error(str(exc))
        return 2
    print(f"backup written: {path}")
    if audit_path is not None:
        print(f"audit backup written: {audit_path}")
    return 0


def _verify_backup(path: str) -> int:
    import backup
    import notify

    try:
        info = backup.validate_backup(path)
    except (OSError, ValueError, sqlite3.Error) as exc:
        notify.send("backup_failed", f"Backup verification failed for {path}: {exc}",
                    details={"path": str(path), "error": str(exc)})
        console.error(str(exc))
        return 2
    print(f"backup ok: {info['path']} ({info['jobs']} job(s), "
          f"{info['assignments']} assignment(s))")
    return 0


def _verify_latest_backup() -> int:
    import backup
    import notify

    try:
        path = backup.latest_backup()
        info = backup.validate_backup(path)
    except (OSError, ValueError, sqlite3.Error) as exc:
        notify.send("backup_failed", f"Latest backup verification failed: {exc}",
                    details={"error": str(exc)})
        console.error(str(exc))
        return 2
    print(f"backup ok: {info['path']} ({info['jobs']} job(s), "
          f"{info['assignments']} assignment(s))")
    return 0


def _restore_db(path: str, *, confirmed: bool, force: bool = False) -> int:
    import backup

    if not confirmed:
        console.error("restoring replaces the live database; stop the web/worker services "
                      "first and pass --yes")
        return 2
    try:
        result = backup.restore_database(path, force=force)
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        console.error(str(exc))
        return 2
    print(f"restored: {result['restored']} (from {result['backup']}, "
          f"{result['jobs']} job(s), {result['assignments']} assignment(s))")
    if result.get("safety_copy"):
        print(f"safety copy: {result['safety_copy']}")
    return 0


def _cleanup_archive(*, apply: bool) -> int:
    import retention

    try:
        result = retention.cleanup_archive(dry_run=not apply)
    except (OSError, sqlite3.Error) as exc:
        console.error(str(exc))
        return 2
    verb = "deleted" if apply else "would delete"
    print(f"archive cleanup ({'applied' if apply else 'dry-run'}): "
          f"{result['would_delete']} unreferenced file(s), {result['total_bytes']} bytes "
          f"older than {result['days']} days (cutoff {result['cutoff']})")
    for item in result["files"]:
        print(f"  {verb}: {item['path']} ({item['size_bytes']} bytes, {item['modified_at']})")
    for error in result["errors"]:
        console.error(f"could not delete {error['path']}: {error['error']}")
    if not apply and result["would_delete"]:
        print("pass --yes to delete these unreferenced files")
    return 1 if result["errors"] else 0


def _prune_decks(*, apply: bool) -> int:
    import deck_retention
    import retention
    from portal import Portal

    try:
        local_plan = retention.plan_local_deck_cleanup()
    except (OSError, sqlite3.Error) as exc:
        console.error(str(exc))
        return 2
    try:
        with Portal() as portal:
            switch_plan = deck_retention.plan_deck_prune(portal)
            mode = "applied" if apply else "dry-run"
            print(f"switch deck retention ({mode}, keep newest "
                  f"{switch_plan['keep_per_trunk']} per trunk + assigned/protected):")
            print(f"  delete {len(switch_plan['delete'])} deck(s), "
                  f"keep {len(switch_plan['kept'])}, skip {len(switch_plan['skipped'])}")
            for item in switch_plan["delete"]:
                print(f"  {'deleted' if apply else 'would delete'}: deck #{item['deck_id']} "
                      f"'{item['name']}' on {item['trunk_name']} ({item['reason']})")
            for item in switch_plan["skipped"]:
                print(f"  skipped: deck #{item['deck_id']} '{item.get('name')}' ({item['reason']})")
            switch_result = (deck_retention.apply_deck_prune(portal, switch_plan)
                             if apply else {"deleted": [], "refused": [], "errors": []})
    except Exception as exc:  # noqa: BLE001 - portal/network failures abort cleanly
        console.error(str(exc))
        return 2
    print(f"local deck archive retention ({'applied' if apply else 'dry-run'}, keep newest "
          f"{local_plan['keep_per_trunk']} deck job(s) per trunk + non-terminal jobs):")
    print(f"  {'delete' if apply else 'would clean'} {local_plan['would_delete_jobs']} job(s), "
          f"{local_plan['would_delete_files']} file(s), {local_plan['total_bytes']} bytes")
    for item in local_plan["jobs"]:
        print(f"  {'deleted' if apply else 'would delete'} job #{item['job_id']} "
              f"'{item.get('deck_name') or '—'}' on {item.get('trunk_name') or item['trunk_id']} "
              f"({len(item['files'])} file(s), {item['size_bytes']} bytes)")
    local_result = (retention.cleanup_local_decks(dry_run=False, plan=local_plan)
                    if apply else {"errors": [], "deleted_files": []})
    if not apply:
        print("dry-run only; pass --yes to delete these older switch decks and local files")
    for error in switch_result.get("errors", []):
        console.error(f"switch delete failed for deck {error['deck_id']}: {error['error']}")
    for item in switch_result.get("refused", []):
        print(f"  refused: deck #{item['deck_id']} ({item['reason']})")
    for error in local_result.get("errors", []):
        console.error(f"local cleanup failed for {error['path']}: {error['error']}")
    return 1 if (switch_result.get("errors") or local_result.get("errors")) else 0


def _self_test() -> int:
    """End-to-end scratch-deck round trip on the test trunk only; cleans up after itself."""
    import self_test

    try:
        with Portal() as portal:
            steps = self_test.run_self_test(portal)
    except (self_test.SelfTestError, ValueError, RuntimeError, OSError,
            sqlite3.Error, requests.RequestException) as exc:
        console.error(f"self-test failed: {console.reason(exc)}")
        return 2
    console.section("Self-test")
    console.field("Trunk", self_test.TEST_TRUNK_NAME)
    for item in steps:
        detail = f" {console.dim(item['detail'])}" if item.get("detail") else ""
        console.ok(f"{item['step']}{detail}")
    console.field("Result", console.green("done - scratch deck deleted and previous deck restored"))
    return 0


def _check_portal(*, trunk: str | None = None, include_export: bool = False) -> int:
    """Read-only portal API contract probe (optionally verify deck row export)."""
    import portal_contract

    try:
        with Portal() as portal:
            report = portal_contract.probe(
                portal, trunk_name=trunk, include_export=include_export)
    except Exception as exc:  # noqa: BLE001 - probe reports failures without a traceback
        console.error(str(exc))
        return 2
    for check in report["checks"]:
        status = "OK" if check["ok"] else "FAIL"
        print(f"[{status}] {check['name']}: {check['detail']}")
    print(f"portal contract: {'ok' if report['ok'] else 'failed'} "
          f"(trunk={report.get('trunk_id')}, deck={report.get('deck_id')})")
    return 0 if report["ok"] else 2


def _timing_report() -> int:
    import timing

    rows = timing.summarize()
    if not rows:
        print(f"no timing records in {config.TIMING_LOG} yet")
        return 0
    print(f"{'SCOPE':10s} {'OPERATION':34s} {'COUNT':>7s} {'AVG_MS':>9s} "
          f"{'P95_MS':>9s} {'MAX_MS':>9s} {'TOTAL_MS':>11s}")
    for row in rows:
        print(f"{row['scope'][:10]:10s} {row['name'][:34]:34s} {row['count']:7d} "
              f"{row['avg_ms']:9.2f} {row['p95_ms']:9.2f} {row['max_ms']:9.2f} "
              f"{row['total_ms']:11.2f}")
    return 0


def _needs_setup(args: argparse.Namespace) -> bool:
    """Explain a missing portal login up front, and name the file to fix.

    Credentials live in ``.env`` and are edited by hand - there is deliberately no prompt that
    collects them, because a mistyped password would overwrite a working one. Only interactive
    conversion runs are gated: the worker and the queue commands report their own errors and must
    not be blocked by advice nobody is watching.
    """
    if not _is_interactive_conversion(args) or not setup_check.missing_credentials():
        return False
    _paint_setup()
    console.blank()
    console.line(f"{INDENT}{console.dim('edit the file above, set both values, then run again')}")
    return True


def _is_interactive_conversion(args: argparse.Namespace) -> bool:
    """The one path that cannot work without credentials."""
    return not any((args.install_scheduler, args.remove_scheduler, args.list_assignments,
                    args.cancel_assignment is not None, args.run_scheduled, args.test_worker,
                    args.version, args.status, args.tray, args.dry_run, args.worker,
                    args.backup_db, args.verify_backup, args.verify_latest_backup,
                    args.restore_db, args.cleanup_archive,
                    args.prune_decks, args.timing_report, args.check_portal,
                    args.check_portal_export, args.self_test, args.yes, args.force))


def _paint_setup() -> None:
    """Say exactly what is missing and where it goes - not a one-line error, later."""
    checks = setup_check.check()
    console.section("First Run Setup")
    # Size the label column to the longest name: "Portal login" is wider than LABEL_WIDTH.
    width = max(len(entry.name) for entry in checks) + 2
    rows = [f"{console.dim(entry.name.ljust(width))}{_setup_value(entry)}" for entry in checks]
    console.panel("Setup", rows)


def _setup_value(entry) -> str:
    paint = {"ok": console.green, "warn": console.yellow}.get(entry.level, console.red)
    return paint(entry.detail)


def _wants_menu(argv: list[str] | None) -> bool:
    """No arguments on an interactive launch means "show the control panel"."""
    given = sys.argv[1:] if argv is None else list(argv)
    return not given and sys.stdin.isatty()


def _dispatch(args: argparse.Namespace, ask) -> int:
    if args.install_scheduler:
        return _install_scheduler()
    if args.remove_scheduler:
        return _remove_scheduler()
    if args.list_assignments:
        return _list_assignments()
    if args.cancel_assignment is not None:
        return _cancel_assignment(args.cancel_assignment)
    if args.run_scheduled:
        return _run_scheduled()
    if args.test_worker:
        return _test_worker()
    _validate_cli_flags(args)
    return _convert_and_upload(args, ask)


def _convert_and_upload(args: argparse.Namespace, ask) -> int:
    inputs = resolve_inputs(args.files)
    if args.dry_run:
        return _dry_run(args, inputs, ask)
    with Portal() as portal:
        trunk, carrier = choose_trunk(portal, args.trunk, ask)
        conversion = convert_files(
            inputs,
            billing_cycle=args.billing_cycle,
            ask=ask,
            merge=args.merge,
            effective_date=args.effective_date,
            out_dir=args.out_dir,
            trunk_key=trunk.get("name"),
        )
        result = _run_and_schedule(portal, trunk, carrier, conversion, ask, args)
    if result.exit_code == 0 and result.deck_id is not None:
        _archive_sources(inputs)
    return result.exit_code


def _dry_run(args: argparse.Namespace, inputs, ask) -> int:
    """Convert, validate and write, then stop before any portal side effect."""
    from report import print_first_error, print_report

    trunk_name = str(args.trunk or "DRY RUN")
    trunk = {"name": trunk_name, "id": None}
    conversion = convert_files(
        inputs,
        billing_cycle=args.billing_cycle,
        ask=ask,
        merge=args.merge,
        effective_date=args.effective_date,
        out_dir=args.out_dir,
        trunk_key=args.trunk or None,
    )
    print_report(trunk, "", build_deck_name(trunk_name, conversion.effective_date), conversion)
    if _has_errors(conversion.issues) or not conversion.written_paths:
        print_first_error(conversion.issues)
        return 1
    console.blank()
    console.field("Result", console.dim("dry run - nothing was created, uploaded or archived"))
    return 0


def menu_items() -> tuple[tuple[str, tuple[str, ...]], ...]:
    """The panel rows for this host - Open Folders only where a file manager exists."""
    if _open_folder_available():
        return MENU
    return tuple(item for item in MENU if item[1][0] != "folders")


def _open_folder_available() -> bool:
    """True when there is something that can actually open a folder."""
    return bool(shutil.which("explorer" if os.name == "nt" else "xdg-open"))


def _menu(ask) -> int:
    """Run the control panel under the session lock, then hand off to the tray on Windows."""
    lock = session_lock.SessionLock(config.SESSION_LOCK)
    if not lock.acquire():
        console.error("Dumm-E is already running in the tray or another control panel")
        return 2
    try:
        return _menu_loop(ask)
    finally:
        lock.release()
        _start_tray()


def _menu_loop(ask) -> int:
    """The panel loop itself; ``_menu`` owns the session lock around this."""
    _invalidate_state()
    while True:
        try:
            state_now = _gather_state()
            console.clear()
            console.banner("control panel")
            _paint_status(state_now)
            items = menu_items()
            labels = [label for label, _ in items]
            notes = [_menu_notes(state_now).get(action[0], "") for _, action in items]
            chosen = ask_choice(ask, "Options", labels, notes=notes)
            action = {label: action for label, action in items}.get(chosen, ("quit",))
            if action[0] == "quit":
                return 0
            if _run_action(action, ask, state_now):
                # Hold the screen so a run log is readable before the next clear wipes it.
                console.pause()
            # Whatever the action did may have changed the queue or the worker, so the next
            # paint must re-read rather than show what was true before the user's own click.
            _invalidate_state()
        except MissingInput as exc:
            console.blank()
            console.error(str(exc))
            return 2
        except Cancelled:
            # ESC at the top level is a normal way to leave; nothing to report.
            return 0
        except KeyboardInterrupt:
            console.blank()
            return 130
        except (UnknownLayout, ValueError, OSError,
                RuntimeError, sqlite3.Error, requests.RequestException) as exc:
            console.blank()
            console.error(str(exc))
            console.pause()


def _start_tray() -> None:
    """Windows only: keep the worker alive with a tray icon after the panel closes."""
    if os.name != "nt" or os.environ.get("DUMME_NO_TRAY"):
        return
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    exe = str(pythonw if pythonw.exists() else sys.executable)
    try:
        subprocess.Popen(
            [exe, str(config.ROOT / "dumm_e.py"), "--tray"],
            cwd=str(config.ROOT),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError as exc:
        from tray import _log

        _log(f"could not start tray: {exc}")


# The snapshot is a couple of hundred milliseconds of real work (a subprocess, a schema check and
# a queue query). Reusing it for a second keeps a burst of repaints instant without ever showing
# stale state for longer than a hiccup.
STATE_TTL_SECONDS = 1.0
_state_cache: tuple[float, dict] | None = None


def _gather_state() -> dict:
    """One checked snapshot of runtime state, so no hint on screen is hardcoded.

    Reused for ``STATE_TTL_SECONDS`` so a burst of repaints costs one read, not one each. The
    menu loop calls ``_invalidate_state()`` after every action, so a repaint that follows a
    click always re-reads rather than showing what was true before it.
    """
    global _state_cache
    now = time.monotonic()
    if _state_cache and now - _state_cache[0] < STATE_TTL_SECONDS:
        return _state_cache[1]
    snapshot = _read_state()
    _state_cache = (now, snapshot)
    return snapshot


def _invalidate_state() -> None:
    """Forget the cached snapshot, so the next paint reads the truth from scratch."""
    global _state_cache
    _state_cache = None


def _read_state() -> dict:
    """The unchecked snapshot: every number here comes from a real source, never a constant."""
    worker = scheduler.task_status()
    level, message = scheduler.worker_health(worker)
    jobs = assignments.list_all()
    return {
        "files": len(scan_folder(Path(config.INBOX_DIR))),
        "pending": sum(1 for row in jobs
                       if row["status"] in (assignments.PENDING, assignments.RUNNING)),
        "failed": sum(1 for row in jobs if row["status"] == assignments.FAILED),
        "worker_text": _paint_health(level, message),
        "worker_level": level,
        "worker_message": message,
        "worker": worker,
        "last_trunk": state.get("last_trunk"),
    }


# The panel views live in panel.py; the aliases keep the CLI's existing call sites and tests.
_paint_health = panel.paint_health
_menu_notes = panel.menu_notes
_paint_status = panel.paint_status
_assignment_note = panel.assignment_note


def _run_action(action: tuple[str, ...], ask, state_now: dict) -> bool:
    """Dispatch one panel action; returns True when it printed something worth reading.

    ``Cancelled`` anywhere inside is caught here and reported as "nothing happened", so backing
    out of a submenu or a prompt returns to the panel instead of ending the program.
    """
    try:
        return _dispatch_action(action, ask, state_now)
    except Cancelled:
        return False


def _dispatch_action(action: tuple[str, ...], ask, state_now: dict) -> bool:
    """The action table behind ``_run_action``."""
    name = action[0]
    if name == "convert":
        return _convert_menu(ask, state_now)
    if name == "assignments":
        return _submenu(ask, "Scheduled Assignments", ASSIGNMENTS_MENU)
    if name == "run_due":
        _run_due_now(ask)
        return True
    if name == "live":
        _whats_live()
        return True
    if name == "worker":
        return _submenu(ask, "Worker Settings", WORKER_MENU)
    if name == "folders":
        return _submenu(ask, "Open Folders", FOLDERS_MENU)
    return False


def _submenu(ask, title: str, items: tuple[tuple[str, tuple[str, ...]], ...]) -> bool:
    """A nested panel. An action drops back to the parent so the status repaints; Back does too."""
    labels = [label for label, _ in items]
    chosen = ask_choice(ask, title, labels)
    action = {label: action for label, action in items}.get(chosen, ("back",))
    if action[0] == "back":
        return False
    return _perform(action, ask)


def _perform(action: tuple[str, ...], ask) -> bool:
    """The leaf actions reachable from a submenu; True when it printed something."""
    key, verb = action[0], (action[1] if len(action) > 1 else "")
    if key == "assignments":
        if verb == "export":
            _export_run_log()
        else:
            _manage_assignments(ask)
        return True
    if key == "worker":
        return _worker_action(verb, ask)
    if key == "folders":
        target = {"inbox": config.INBOX_DIR, "converted": config.CONVERTED_DIR,
                  "processed": config.PROCESSED_DIR, "logs": config.ROOT / "logs"}.get(verb)
        if target is not None:
            _open_folder(target)
            return True
    return False


def _worker_action(verb: str, ask) -> bool:
    """Set the interval, run the self-check, or install/remove the worker."""
    if verb == "interval":
        _set_interval(ask)
        return True
    if verb == "test":
        _test_worker()
        return True
    if verb == "install":
        _install_scheduler()
        return True
    if verb == "remove" and ask_confirm(ask, "remove the worker? (y/N)", default=False):
        _remove_scheduler()
        return True
    return False


def _convert_menu(ask, state_now: dict) -> bool:
    """Convert & Upload Ratedeck: all of the inbox, some of it, or files from elsewhere."""
    labels = [label for label, _ in CONVERT_MENU]
    inbox_note = f"Inbox: {state_now['files']} file(s)" if state_now["files"] else ""
    notes = [inbox_note, inbox_note, "", ""]
    chosen = ask_choice(ask, "Convert & Upload Ratedeck", labels, notes=notes)
    action = {label: action for label, action in CONVERT_MENU}.get(chosen, ("back",))
    verb = action[1] if len(action) > 1 else ""
    if verb == "inbox":
        _dispatch(_parse_args([]), ask)
        return True
    if verb == "select":
        _choose_inbox_files(ask)
        return True
    if verb == "files":
        _choose_files(ask)
        return True
    return False


def _choose_inbox_files(ask) -> int:
    """Tick which inbox files to convert. The ones you leave alone stay untouched."""
    available = scan_folder(Path(config.INBOX_DIR))
    if not available:
        console.warn("no rate deck files in the inbox - put some there and try again")
        return 0
    console.section("Inbox")
    labels = [path.name for path in available]
    chosen = ask_many(ask, "which files?", labels)
    picked = [path for path in available if path.name in chosen]
    if not picked:
        return 0
    console.section("Selected")
    for path in picked:
        console.bullet(path.name)
    return _dispatch(_parse_args([str(path) for path in picked]), ask)


def _trunk_status() -> None:
    """What every trunk is assigned right now - and whether that deck still exists."""
    panel.trunk_status(Portal)


def _deck_records() -> list[dict]:
    return panel.deck_records()


def _deck_history() -> None:
    panel.deck_history()


def _native_pick() -> tuple[bool, Path | None]:
    """``(available, chosen)`` from a native file dialog, or ``(False, None)`` when there is none.

    ``available`` is False when tkinter or a display is missing (headless server); the caller
    then falls back to typing a path. A cancel returns ``(True, None)``.
    """
    try:
        import tkinter as tk
        from tkinter import filedialog
    except Exception:  # noqa: BLE001 - no tkinter: fall back to typing the path
        return False, None
    try:
        root = tk.Tk()
        root.withdraw()
        try:
            chosen = filedialog.askopenfilename(
                title="Choose a rate deck file",
                filetypes=[("Rate decks", "*.csv *.xlsx *.zip"), ("All files", "*.*")],
            )
        finally:
            root.destroy()
    except Exception:  # noqa: BLE001 - no display (Tk/TclError): fall back to typing
        return False, None
    return True, (Path(chosen) if chosen else None)


def _choose_files(ask) -> int:
    """Let the user point at a file or folder instead of the inbox."""
    available, picked = _native_pick()
    if available:
        if picked is None:                       # cancelled the dialog: do nothing
            return 0
        path = picked
    else:
        answer = str(ask("path to a file or folder")).strip().strip('"')
        if not answer:
            return 0
        path = Path(answer).expanduser()
    if path.is_dir():
        files = scan_folder(path)
    elif path.is_file():
        files = [path]
    else:
        raise FileNotFoundError(f"not found: {path}")
    if not files:
        raise ValueError(f"no rate deck files in {path}")
    console.section("Selected")
    for file in files:
        console.bullet(file.name)
    return _dispatch(_parse_args([str(file) for file in files]), ask)


def _whats_live() -> None:
    """One screen answering "what is on the switch": our decks, and what each trunk points at."""
    panel.whats_live(Portal)


def _export_run_log() -> None:
    """Write assignments + deck responses to data/exports/*.csv and show where they went."""
    from export import export_run_log

    paths = export_run_log()
    console.section("Run Log Exported")
    for path in paths:
        console.bullet(str(path))


def _open_folder(folder) -> int:
    """Open the folder in the host's file manager; print the path when there isn't one.

    On a server there is usually no desktop to open, so the path is the honest answer.
    """
    target = Path(folder)
    target.mkdir(parents=True, exist_ok=True)
    opener = "explorer" if os.name == "nt" else "xdg-open"
    if shutil.which(opener):
        try:
            subprocess.run([opener, str(target)], check=False,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as exc:
            console.warn(f"could not open {target}: {exc}")
            console.field("Folder", str(target))
    else:
        console.field("Folder", str(target))
    return 0


def _assignment_option(row) -> str:
    return (f"{row['id']}  {display_utc(row['run_at'])}  {row['deck_name']} #{row['deck_id']} -> "
            f"{row['trunk_name']}")


def _manage_assignments(ask) -> int:
    """Stay in the queue: act on one job, repaint, keep going until the human says Back."""
    while True:
        _list_assignments()
        rows = [row for row in assignments.list_all() if _is_actionable(row)]
        if not rows:
            console.blank()
            console.ok("nothing pending, failed or reversible")
            return 0
        options = [_assignment_option(row) for row in rows] + ["Back"]
        chosen = ask_choice(ask, "which assignment?", options)
        if chosen == "Back" or chosen not in options:
            return 0
        row = rows[options.index(chosen)]
        _assignment_actions(row, ask)


def _is_actionable(row) -> bool:
    """Pending/running can be cancelled, failed can be retried, done can be rolled back."""
    return (row["status"] in (assignments.PENDING, assignments.RUNNING, assignments.FAILED)
            or _is_rollbackable(row))


def _is_rollbackable(row) -> bool:
    return (row["status"] == assignments.DONE
            and not row.get("rolled_back_at")
            and int(row.get("previous_captured") or 0) == 1)


def _assignment_actions(row, ask) -> None:
    """Offer only the actions that make sense for this job's current state."""
    actions = _actions_for(row)
    if not actions:
        console.blank()
        if row["status"] == assignments.RUNNING:
            console.field("Job", console.dim(f"#{row['id']} is running - wait for it to finish"))
        else:
            console.field("Job", console.dim(f"#{row['id']} needs no action"))
        return
    chosen = ask_choice(ask, f"job #{row['id']} - what now?", [label for label, _ in actions])
    action = dict(actions).get(chosen)
    if action is None:
        return
    action(row, ask)


def _actions_for(row) -> list[tuple[str, object]]:
    """The menu for one job. ``failed`` jobs can be retried, ``done`` ones reversed.

    A ``running`` job offers nothing: it may already be PATCHing the trunk, so cancelling or
    rescheduling it would not undo that and could race the worker.
    """
    status = row["status"]
    if status == assignments.PENDING:
        return [("Change date/time", _reschedule_action), ("Cancel it", _cancel_action)]
    if status == assignments.FAILED:
        return [("Retry it", _retry_action), ("Cancel it", _cancel_action)]
    if _is_rollbackable(row):
        target = row.get("previous_deck_id")
        restore = f"deck #{target}" if target is not None else "no deck"
        return [(f"Roll back to {restore}", _rollback_action)]
    return []


def _reschedule_action(row, ask) -> None:
    """Move a pending job to a new local date and time, then show the queue again."""
    current = dt.datetime.strptime(str(row["run_at"]), config.UTC_FORMAT).replace(
        tzinfo=dt.timezone.utc).astimezone()
    console.section(f"Change assignment {row['id']}")
    console.field("Deck", console.bold(str(row["deck_name"] or row["deck_id"])))
    console.field("Trunk", console.bold(str(row["trunk_name"])))
    console.field("Now due", console.dim(display_local(str(row["run_at"]))))

    run_at = ask_for_instant(
        ask,
        current.strftime(config.DECK_NAME_DATE_FORMAT),
        current.strftime("%H:%M"),
    )
    if not ask_confirm(ask, f"move it to {display_local(run_at)}? (y/N)", default=False):
        return
    if assignments.reschedule(int(row["id"]), run_at):
        console.ok(f"assignment {row['id']} now due {display_local(run_at)} "
                   f"({display_utc(run_at)})")
    else:
        console.warn(f"assignment {row['id']} is already finished - it was not changed")


def _cancel_action(row, ask) -> None:
    if ask_confirm(ask, f"cancel assignment {row['id']}? (y/N)", default=False):
        _cancel_assignment(row["id"])


def _retry_action(row, ask) -> None:
    """Reset a failed job so the next worker run tries it again."""
    if ask_confirm(ask, f"retry assignment {row['id']}? (y/N)", default=False):
        _retry_assignment(row)


def _rollback_action(row, ask) -> None:
    target = row.get("previous_deck_id")
    restore = f"deck #{target}" if target is not None else "no deck at all"
    if ask_confirm(ask, f"put '{row['trunk_name']}' back on {restore}? (y/N)", default=False):
        with Portal() as portal:
            result = rollback_job(portal, row["id"])
        report_rollback(result)


def _retry_assignment(row) -> int:
    """Re-queue a failed job with the same deck, trunk and run time."""
    job_id = assignments.schedule(
        deck_id=int(row["deck_id"]), deck_name=str(row["deck_name"] or ""),
        trunk_id=int(row["trunk_id"]), trunk_name=str(row["trunk_name"] or ""),
        run_at=str(row["run_at"]),
    )
    console.ok(f"assignment {job_id} queued again - the worker will retry it")
    return 0


def _install_scheduler() -> int:
    minutes = scheduler.configured_interval()
    scheduler.install(minutes)
    console.ok(f"installed the worker - {worker_schedule.label(minutes)}")
    return 0


def _set_interval(ask) -> int:
    """Pick the worker interval from the allowed slots, then reinstall so it takes effect."""
    current = scheduler.configured_interval()
    slots = list(config.WORKER_INTERVAL_SLOTS)
    labels = [worker_schedule.menu_label(minutes) +
              ("  (current)" if minutes == current else "") for minutes in slots]
    chosen = ask_choice(ask, "worker run interval", labels)
    if chosen not in labels:
        return 0
    minutes = slots[labels.index(chosen)]
    scheduler.save_interval(minutes)
    console.ok(f"interval set to {worker_schedule.label(minutes)}")
    if scheduler.installed():
        scheduler.install(minutes)
        console.ok("reinstalled the worker with the new interval")
    else:
        console.field("Worker", console.dim("not installed - the interval applies when you install it"))
    return 0


def _hash_password() -> int:
    """Print a ``WEB_PASSWORD_HASH=scrypt$...`` line for ``.env`` (never echoes the password)."""
    import getpass

    from webapp.security import hash_password

    if sys.stdin.isatty():
        first = getpass.getpass("Dashboard password: ")
        second = getpass.getpass("Repeat password: ")
        if first != second:
            print("passwords do not match", file=sys.stderr)
            return 2
        password = first
    else:
        password = sys.stdin.readline().rstrip("\n")
    if not password:
        print("empty password", file=sys.stderr)
        return 2
    print(f"WEB_PASSWORD_HASH={hash_password(password)}")
    return 0


def _portal_health_payload() -> dict:
    """Persisted portal API health for ``--status``; never raises."""
    try:
        import portal_health
        return portal_health.summary()
    except Exception as exc:  # noqa: BLE001 - a probe must never traceback
        return {
            "status": "unknown", "level": "info",
            "label": f"Portal API health unavailable: {exc}",
            "checks": [], "failing": [], "last_checked_at": None,
            "last_success_at": None, "first_failure_at": None,
            "blocked": False, "enabled": False,
        }


def _status(*, as_json: bool = False) -> int:
    """A worker probe for scripts and SSH, without the panel or a login.

    ``--json`` emits one machine-readable object for monitoring; the exit code is unchanged
    (0 only when the worker is healthy).
    """
    try:
        status = scheduler.task_status()
    except Exception as exc:  # noqa: BLE001 - a probe must never traceback
        if as_json:
            print(json.dumps({"level": "fail", "message": f"status check failed: {exc}"},
                             ensure_ascii=False))
        else:
            console.fail(f"status check failed: {console.reason(exc)}")
        return 1
    level, message = scheduler.worker_health(status)
    portal_state = _portal_health_payload()
    required = session_lock.required()
    try:
        active = session_lock.is_held(config.SESSION_LOCK) if required else False
    except OSError:
        active = False
    portal_broken = (bool(portal_state.get("enabled", True))
                     and portal_state.get("status") == "broken")
    healthy = level == "ok" and not portal_broken

    if as_json:
        print(json.dumps(_status_payload(level, message, status, active, required,
                                         portal_state=portal_state),
                         ensure_ascii=False))
        return 0 if healthy else 1

    console.line(f"Worker: {message}")
    if required:
        console.line(f"Session: {'active' if active else 'not running'}")
    else:
        console.line("Session: not required (headless worker)")
    if status:
        if status.get("next_run"):
            console.line(f"Next run: {display_local(status['next_run'])}")
        if status.get("interval_minutes"):
            console.line(f"Interval: {worker_schedule.label(status['interval_minutes'])}")
    console.line(f"Portal API: {portal_state.get('label')}")
    failing = portal_state.get("failing") or []
    if failing:
        first = failing[0]
        target = (" ".join(part for part in (first.get("method"), first.get("endpoint"))
                           if part) or first.get("name"))
        console.line(f"  {target}: {first.get('kind_label') or first.get('detail')}")
    return 0 if healthy else 1


def _status_payload(level: str, message: str, status: dict | None, active: bool,
                    required: bool = True, *,
                    portal_state: dict | None = None) -> dict:
    """The JSON shape of ``--status``: stable keys, raw timestamps plus a local rendering."""
    payload: dict = {"level": level, "message": message, "session_active": active,
                     "session_required": required}
    if status:
        for key in ("installed", "enabled", "last_run", "last_result", "next_run",
                    "interval_minutes", "interactive_only", "locale_error"):
            if key in status:
                payload[key] = status[key]
        if status.get("next_run"):
            payload["next_run_local"] = display_local(status["next_run"])
        if status.get("interval_minutes"):
            payload["interval_label"] = worker_schedule.label(status["interval_minutes"])
    if portal_state is not None:
        payload["portal_api"] = portal_state
    return payload


def _test_worker() -> int:
    """The read-only self-check: prove the worker will fire, without touching the switch."""
    checks = []
    try:
        checks = worker_check.run()
    except Exception as exc:  # noqa: BLE001 - a broken check must report, not crash the panel
        console.fail(f"self-check could not run: {exc}")
        return 1

    console.section("Worker Self-Check")
    width = max(len(check.name) for check in checks) + 2
    rows = [_check_row(check, width) for check in checks]
    console.panel("Checks", rows)
    failed = worker_check.failures(checks)
    if failed:
        console.blank()
        console.fail(f"{len(failed)} check(s) failed - the worker will not run correctly")
        return 1
    console.blank()
    console.ok("the worker is wired correctly")
    return 0


def _check_row(check, width: int) -> str:
    """Name on the left, verdict in colour, badge pinned right - never let them collide."""
    head = f"{console.dim(check.name.ljust(width))}{_check_value(check)}"
    return console.split_content(head, _check_badge(check.level))


def _check_value(check) -> str:
    paint = {"ok": console.green, "warn": console.yellow,
             "fail": console.red}.get(check.level, console.dim)
    return paint(check.detail)


def _check_badge(level: str) -> str:
    text = {"ok": "OK", "warn": "WARN", "fail": "FAIL"}.get(level, "INFO")
    return console.badge(text, level)


def _remove_scheduler() -> int:
    scheduler.remove()
    console.ok("removed the worker")
    return 0


def _run_due_now(ask) -> int:
    """Show what is due and assign it only after confirmation."""
    due = assignments.due(assignments.now_utc())
    if not due:
        console.ok("No assignments are due")
        return 0
    console.section("Due Now")
    for job in due:
        console.bullet(f"deck {job['deck_id']} -> '{job['trunk_name']}'  "
                       f"{console.dim(display_utc(job['run_at']))}")
    if not ask_confirm(ask, f"assign {len(due)} deck(s) now? (y/N)", default=False):
        return 0
    with Portal() as portal:
        results = run_due(portal)
    return report_results(results)


def _list_assignments() -> int:
    """Show the queue so a wrong schedule is visible before it fires."""
    rows = assignments.list_all()
    if not rows:
        console.ok("No Scheduled Assignments")
        return 0
    console.section("Scheduled Assignments")
    console.table(
        ("ID", "RUN AT (UTC)", "STATUS", "DECK", "TRUNK"),
        (_assignment_cells(row) for row in rows),
    )
    for row in rows:
        if row["last_error"] and row["status"] == assignments.FAILED:
            console.fail(f"#{row['id']} {console.reason(row['last_error'])}")
    return 0


_assignment_cells = panel.assignment_cells
_short = panel.short


def _cancel_assignment(job_id: int) -> int:
    """Cancel a pending/running assignment by id."""
    if assignments.cancel(job_id):
        console.ok(f"cancelled assignment {job_id}")
        return 0
    console.error(f"assignment {job_id} not found, running, or already finished")
    return 1


def _validate_cli_flags(args: argparse.Namespace) -> None:
    """Validate CLI flag formats up front before touching the inbox or portal."""
    if args.billing_cycle is not None:
        parse_billing_cycle(args.billing_cycle)
    if args.effective_date:
        to_iso(args.effective_date)
    if args.assign_date:
        require_date(args.assign_date)
    if args.assign_time:
        if not args.assign_date:
            raise ValueError("--assign-time needs --assign-date")
        require_time(args.assign_time)
    if args.assign_now and args.assign_date:
        raise ValueError("use either --assign-now or --assign-date, not both")
    if args.assign_now and args.assign_time:
        raise ValueError("--assign-now cannot be combined with --assign-time")
    if args.no_assign and (args.assign_now or args.assign_date):
        raise ValueError("--no-assign cannot be combined with --assign-now or --assign-date")
    if args.dry_run and (args.assign_now or args.assign_date):
        raise ValueError("--dry-run cannot be combined with --assign-now or --assign-date")


def _flush_notifications() -> None:
    try:
        import notify
        notify.deliver_pending(limit=config.NOTIFY_FLUSH_LIMIT)
    except Exception:  # noqa: BLE001 - notification flushing is best-effort
        pass


def _run_scheduled() -> int:
    """The worker entry point: assign every due deck, then report."""
    try:
        with Portal() as portal:
            results = run_due(portal)
    finally:
        _flush_notifications()
    return report_results(results)


def _run_scheduled_logged() -> int:
    """The worker as a log line: ``2026-12-09 03:00:01  ran  1 assigned  exit 0``.

    Deliberately not the interactive presentation. A headless run has no reader at the time it
    happens; its output is read later to answer "when did this last run, and did it work", so a
    timestamp and a result on one line beat a box that repeats identically forever.
    """
    stamp = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if session_lock.required() and not session_lock.is_held(config.SESSION_LOCK):
        console.line(f"{stamp}  skipped  no active TUI/tray session")
        return 0
    try:
        with Portal() as portal:
            results = run_due(portal)
    except (MissingInput, ValueError, OSError, RuntimeError, sqlite3.Error,
            requests.RequestException) as exc:
        _flush_notifications()
        console.line(f"{stamp}  failed  {console.reason(exc)}")
        return 1
    except KeyboardInterrupt:
        console.line(f"{stamp}  interrupted")
        return 130
    _flush_notifications()
    if not results:
        console.line(f"{stamp}  ran  nothing due")
        return 0
    done = sum(1 for result in results if result["status"] == assignments.DONE)
    retry = sum(1 for result in results if result.get("will_retry"))
    failed = len(results) - done - retry
    parts = [f"{done} assigned"]
    if retry:
        parts.append(f"{retry} to retry")
    if failed:
        parts.append(f"{failed} failed")
    console.line(f"{stamp}  ran  {', '.join(parts)}")
    # The per-job detail stays, so a failure is still explainable from the log alone.
    for result in results:
        if result["status"] != assignments.DONE:
            console.line(f"{stamp}    deck {result.get('deck_id')} -> "
                         f"'{result.get('trunk_name')}': {console.reason(result.get('error'))}")
    return 1 if failed else 0


def _compute_diff(portal, trunk: dict, conversion, args):
    """Compare the converted deck with the deck assigned to the trunk on the switch.

    Advisory only: a failure to read the active deck warns and returns ``None``; it must never
    stop a run. A short deck also appends the Full/Delta warning to ``conversion.issues`` so the
    existing warning-confirmation gate sees it.
    """
    if getattr(args, "no_diff", False):
        return None
    from diff import DeckDiff, compare_files, delta_warning

    # Re-read the trunk so the diff is against the deck assigned *now*, not the list snapshot.
    active_id = trunk.get("rate_deck_id")
    getter = getattr(portal, "get_trunk_active_deck_id", None)
    if callable(getter) and trunk.get("id") is not None:
        try:
            active_id = getter(trunk["id"])
        except Exception:  # noqa: BLE001 - fall back to the value the menu already had
            pass
    if not active_id:
        return DeckDiff()                 # no active deck: print "nothing to compare"
    if not conversion.written_paths:
        return None
    try:
        with console.spinner("reading the active deck for the diff"):
            rows = portal.get_deck_rows(active_id)
        deck_diff = compare_files(conversion.written_paths, rows, deck_id=active_id)
    except Exception as exc:  # noqa: BLE001 - the diff is a convenience, not a gate
        console.warn(f"could not compare with the active deck: {console.reason(exc)}")
        return None
    warning = delta_warning(deck_diff)
    if warning is not None:
        conversion.issues.append(warning)
    return deck_diff


def _run_and_schedule(portal, trunk: dict, carrier: str, conversion, ask,
                      args) -> PublishResult:
    """Show the run log, create + upload, then offer the separate assignment step."""
    from report import print_diff, print_first_error, print_report

    deck_name = build_deck_name(str(trunk["name"]), conversion.effective_date)
    deck_diff = None
    if not _has_errors(conversion.issues) and conversion.written_paths:
        deck_diff = _compute_diff(portal, trunk, conversion, args)
    print_report(trunk, carrier, deck_name, conversion)
    if deck_diff is not None:
        print_diff(deck_diff)

    # Gate on errors, not on files. "We wrote something" is not the same claim as "it is valid",
    # and publishing is what makes it live on the switch.
    if _has_errors(conversion.issues) or not conversion.written_paths:
        print_first_error(conversion.issues)
        return PublishResult(1)

    if not _confirm_warnings(conversion, ask):
        console.blank()
        console.field("Result", console.yellow("aborted - warnings not accepted"))
        return PublishResult(0)

    result = publish(
        portal,
        deck_name=deck_name,
        carrier_name=carrier,
        trunk_name=str(trunk["name"]),
        conversion=conversion,
        ask=ask,
    )
    if result.exit_code != 0 or result.deck_id is None or args.no_assign:
        return result

    try:
        schedule_after_upload(
            portal,
            deck_id=result.deck_id,
            deck_name=deck_name,
            trunk=trunk,
            effective_date=conversion.effective_date,
            ask=ask,
            assign_date=args.assign_date,
            assign_time=args.assign_time,
            assign_now=args.assign_now,
        )
    except Cancelled:
        # The upload already succeeded. Backing out of the optional assignment step must not
        # abort the run before _convert_and_upload archives the inbox originals.
        console.field("Assignment", console.dim("skipped"))
    except (ValueError, RuntimeError, sqlite3.Error, requests.RequestException) as exc:
        # The deck is already uploaded; a scheduling problem must not lose the source file.
        console.warn(f"the assignment was not scheduled: {console.reason(exc)}")
    return result


def _confirm_warnings(conversion, ask) -> bool:
    """Warnings never block silently: ask before a live upload (proceed if non-interactive)."""
    warnings = [issue for issue in conversion.issues if issue.level == "warn"]
    if not warnings:
        return True
    try:
        return ask_confirm(
            ask, f"{len(warnings)} warnings - upload anyway? (y/N)", default=False)
    except MissingInput:
        console.warn("warnings present; continuing because nobody can confirm")
        return True


def _archive_sources(paths: list[Path]) -> None:
    """Move successfully uploaded inbox originals into inbox/processed/."""
    inbox = Path(config.INBOX_DIR).resolve()
    target = Path(config.PROCESSED_DIR)
    moved = []
    for path in paths:
        source = Path(path)
        try:
            resolved = source.resolve()
        except OSError:
            continue
        if resolved.parent != inbox:
            continue
        target.mkdir(parents=True, exist_ok=True)
        dest = target / source.name
        if dest.exists():
            stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
            dest = target / f"{source.stem}_{stamp}{source.suffix}"
        try:
            shutil.move(str(source), str(dest))
        except OSError as exc:
            console.warn(f"could not archive {source.name}: {exc}")
            continue
        moved.append(dest.name)
    if moved:
        console.field("Archived", f"{len(moved)} file(s) -> {target.name}{os.sep}")


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Convert carrier rate decks and upload them to the switch as a rate deck.",
        epilog="With no files given, every CSV/XLSX/ZIP in the inbox/ drop folder is used. "
               "Converted decks are written to inbox/converted/.",
    )
    parser.add_argument("files", nargs="*", help="rate deck file(s): CSV, XLSX or ZIP")
    parser.add_argument("--trunk", help="trunk name to apply the deck to (else choose from a menu)")
    parser.add_argument("--effective-date", help="effective date, e.g. 11/14/2026")
    parser.add_argument("--billing-cycle", help="init/increment, e.g. 12/6 (prompted if missing)")
    parser.add_argument("--assign-date", help="schedule the assignment for this date, e.g. 12/01/2026")
    parser.add_argument("--assign-time",
                        help="local time for --assign-date, e.g. 22:00 (00:00 if omitted)")
    parser.add_argument("--assign-now", action="store_true",
                        help="assign the deck immediately after upload, no prompt")
    parser.add_argument("--no-assign", action="store_true",
                        help="stop after upload and never schedule an assignment")
    parser.add_argument("--dry-run", action="store_true",
                        help="convert and validate, then stop before creating a deck")
    parser.add_argument("--no-diff", action="store_true",
                        help="skip the rate diff against the trunk's active deck")
    parser.add_argument("--run-scheduled", action="store_true",
                        help="worker mode: assign every due deck and exit")
    parser.add_argument("--worker", action="store_true",
                        help="continuous dashboard worker: tick assignments and commands")
    parser.add_argument("--test-worker", action="store_true",
                        help="self-check the worker (scheduler, schedule, queue, login) and exit")
    parser.add_argument("--status", action="store_true",
                        help="print worker health and next run, then exit")
    parser.add_argument("--json", action="store_true",
                        help="with --status, print one machine-readable JSON object")
    parser.add_argument("--tray", action="store_true",
                        help="keep the Windows worker alive with a system-tray icon")
    parser.add_argument("--version", action="store_true",
                        help="print the version and exit")
    parser.add_argument("--hash-password", action="store_true",
                        help="print a WEB_PASSWORD_HASH line for the dashboard login")
    parser.add_argument("--backup-db", action="store_true",
                        help="write a consistent SQLite backup to data/backups/ and exit")
    parser.add_argument("--verify-backup", metavar="PATH",
                        help="verify a SQLite backup file's integrity and schema, then exit")
    parser.add_argument("--verify-latest-backup", action="store_true",
                        help="verify the newest SQLite backup in data/backups/ and exit")
    parser.add_argument("--restore-db", metavar="PATH",
                        help="restore a SQLite backup into the live database (needs --yes)")
    parser.add_argument("--yes", action="store_true",
                        help="confirm --restore-db or apply --cleanup-archive")
    parser.add_argument("--force", action="store_true",
                        help="with --restore-db, bypass the live worker/web guard")
    parser.add_argument("--cleanup-archive", action="store_true",
                        help="list (dry-run) old unreferenced archive files; --yes deletes them")
    parser.add_argument("--prune-decks", action="store_true",
                        help="dry-run deck retention (keep assigned + newest 4 Dumm-E decks/trunk "
                             "on switch + local archive); --yes deletes")
    parser.add_argument("--timing-report", action="store_true",
                        help="summarize logs/timings.jsonl (count/avg/p95/max/total per operation)")
    parser.add_argument("--check-portal", action="store_true",
                        help="read-only portal API contract probe (metadata/deck; no writes)")
    parser.add_argument("--check-portal-export", action="store_true",
                        help="with --check-portal, also fetch active-deck rows via the export path")
    parser.add_argument("--self-test", action="store_true",
                        help="end-to-end scratch deck round trip on BTCL TNT TRUNK only, then cleanup")
    parser.add_argument("--menu", action="store_true",
                        help="show the interactive control panel")
    parser.add_argument("--install-scheduler", action="store_true",
                        help="install the worker at the configured interval and exit")
    parser.add_argument("--remove-scheduler", action="store_true",
                        help="remove the worker and exit")
    parser.add_argument("--list-assignments", action="store_true",
                        help="show scheduled assignments and exit")
    parser.add_argument("--cancel-assignment", type=int, metavar="ID",
                        help="cancel a pending assignment by id and exit")
    merge = parser.add_mutually_exclusive_group()
    merge.add_argument("--merge", dest="merge", action="store_true",
                       help="merge multiple files into one CSV")
    merge.add_argument("--no-merge", dest="merge", action="store_false",
                       help="keep one converted CSV per input file")
    parser.set_defaults(merge=None)
    parser.add_argument("--out-dir",
                        help="where converted CSVs are written (default inbox/converted)")
    return parser.parse_args(argv)


if __name__ == "__main__":
    raise SystemExit(main())
