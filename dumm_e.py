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
import os
import shutil
import sqlite3
import sys
from pathlib import Path

import requests

import config
import scheduler
import setup_check
from cli_maintenance import (_backup_db, _cleanup_archive, _cleanup_archived_tasks,
                             _cleanup_terminal_files, _prune_decks, _restore_db,
                             _verify_backup, _verify_latest_backup)
from cli_panel import (ASSIGNMENTS_MENU, CONVERT_MENU, MENU, _actions_for, _assignment_cells,
                       _assignment_note, _assignment_option, _cancel_assignment,
                       _choose_files, _deck_history, _deck_records, _dispatch_action,
                       _export_run_log, _is_actionable, _list_assignments,
                       _manage_assignments, _menu, _menu_notes, _open_folder,
                       _paint_status, _perform, _retry_assignment, _run_due_now,
                       _trunk_status)
from cli_status import (_install_scheduler, _portal_health_payload, _remove_scheduler,
                        _status, _test_worker, _timing_report)
from dates import require_date, require_time, to_iso
from domain import Cancelled, MissingInput, UnknownLayout, build_deck_name, parse_billing_cycle
from inputs import resolve_inputs
from portal import Portal
from scheduling import schedule_after_upload
from prompting import ask_confirm, make_ask as _make_ask
from publish import PublishResult, publish
from trunks import choose_trunk
from ui import APP_NAME, APP_VERSION, INDENT, console

# Re-exported for the CLI tests and scripts that reached into the old monolithic module.
__all__ = [
    "main", "Portal", "_make_ask", "scheduler",
    "MENU", "CONVERT_MENU", "ASSIGNMENTS_MENU",
    "_actions_for", "_assignment_cells", "_assignment_note", "_assignment_option",
    "_cancel_assignment", "_choose_files", "_deck_history", "_deck_records",
    "_dispatch_action", "_export_run_log", "_is_actionable", "_list_assignments",
    "_manage_assignments", "_menu", "_menu_notes", "_open_folder", "_paint_status",
    "_perform", "_retry_assignment", "_run_due_now", "_trunk_status",
    "_install_scheduler", "_portal_health_payload", "_remove_scheduler", "_status",
    "_test_worker", "_timing_report",
    "_backup_db", "_verify_backup", "_verify_latest_backup", "_restore_db",
    "_cleanup_archive", "_cleanup_archived_tasks", "_cleanup_terminal_files",
    "_prune_decks",
]


def convert_files(*args, **kwargs):
    """Load the pandas-backed pipeline only when a conversion actually starts.

    Keeping this as a thin wrapper preserves the patch point tests use while letting
    ``--version``, ``--status`` and the queue commands start without importing pandas.
    """
    from pipeline import convert_files as _convert_files

    return _convert_files(*args, **kwargs)


def _has_errors(issues) -> bool:
    return any(issue.level == "error" for issue in issues)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    config.ensure_directories()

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

    if args.cleanup_archived_tasks:
        return _cleanup_archived_tasks(apply=args.yes)

    if args.cleanup_terminal_files:
        return _cleanup_terminal_files(apply=args.yes)

    if args.prune_decks:
        return _prune_decks(apply=args.yes)

    if args.timing_report:
        return _timing_report()

    if args.check_portal:
        return _check_portal(trunk=args.trunk, include_export=args.check_portal_export)

    if args.self_test:
        return _self_test()

    ask = _make_ask()

    if args.menu or _wants_menu(argv):
        return _menu(ask)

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
                    args.cancel_assignment is not None, args.test_worker,
                    args.version, args.status, args.dry_run, args.worker,
                    args.backup_db, args.verify_backup, args.verify_latest_backup,
                    args.restore_db, args.cleanup_archive, args.cleanup_archived_tasks,
                    args.cleanup_terminal_files, args.prune_decks, args.timing_report,
                    args.check_portal,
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

# The snapshot is a couple of hundred milliseconds of real work (a subprocess, a schema check and
# a queue query). Reusing it for a second keeps a burst of repaints instant without ever showing
# stale state for longer than a hiccup.

# The panel views live in panel.py; the aliases keep the CLI's existing call sites and tests.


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
    parser.add_argument("--worker", action="store_true",
                        help="continuous dashboard worker: tick assignments and commands")
    parser.add_argument("--test-worker", action="store_true",
                        help="self-check the worker (systemd, heartbeat, queue, login) and exit")
    parser.add_argument("--status", action="store_true",
                        help="print worker health and last start, then exit")
    parser.add_argument("--json", action="store_true",
                        help="with --status, print one machine-readable JSON object")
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
    parser.add_argument("--cleanup-archived-tasks", action="store_true",
                        help="dry-run old archived tasks; --yes deletes them locally "
                             "(never switch decks)")
    parser.add_argument("--cleanup-terminal-files", action="store_true",
                        help="dry-run old archived originals/converted files for finished tasks; "
                             "--yes deletes the files but keeps task metadata")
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
                        help="install the continuous systemd worker service and exit")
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
