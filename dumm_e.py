"""Dumm-E: convert carrier rate decks and upload them to the switch portal.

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
import subprocess
import sys
from pathlib import Path

import requests

import config
import scheduler
import state
from scheduling import schedule_after_upload
from worker import report_results, run_due
from dates import display_utc, require_date, to_iso
from domain import MissingInput, UnknownLayout, build_deck_name, parse_billing_cycle
from inputs import resolve_inputs, scan_folder
import assignments
from pipeline import convert_files
from portal import Portal
from prompting import ask_choice, ask_confirm, ask_secret, make_ask as _make_ask
from publish import PublishResult, publish
from report import print_first_error, print_report
from trunks import choose_trunk
from ui import console

__all__ = ["main", "Portal", "_make_ask"]


MENU = (
    "Convert & upload from inbox",
    "Choose files to process...",
    "Scheduled assignments (view / cancel)",
    "Run due assignments now",
    "Set up portal login",
    "Install hourly worker",
    "Remove hourly worker",
    "Open inbox folder",
    "Exit",
)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    ask = _make_ask()

    if args.menu or _wants_menu(argv):
        console.banner("control panel")
        return _menu(ask)

    console.banner("scheduled assignments" if args.run_scheduled
                   else "carrier rate deck converter")
    try:
        return _dispatch(args, ask)
    except (MissingInput, UnknownLayout, ValueError, FileNotFoundError,
            RuntimeError, sqlite3.Error, requests.RequestException) as exc:
        console.blank()
        console.error(str(exc))
        return 2
    except KeyboardInterrupt:
        console.blank()
        console.error("cancelled")
        return 130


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
    _validate_cli_flags(args)
    return _convert_and_upload(args, ask)


def _convert_and_upload(args: argparse.Namespace, ask) -> int:
    inputs = resolve_inputs(args.files)
    with Portal() as portal:
        trunk, carrier = choose_trunk(portal, args.trunk, ask)
        conversion = convert_files(
            inputs,
            billing_cycle=args.billing_cycle,
            ask=ask,
            merge=args.merge,
            effective_date=args.effective_date,
            out_dir=args.out_dir,
        )
        result = _run_and_schedule(portal, trunk, carrier, conversion, ask, args)
    if result.exit_code == 0 and result.deck_id is not None:
        _archive_sources(inputs)
    return result.exit_code


def _menu(ask) -> int:
    """Interactive control panel: run an action, then come back to the menu."""
    while True:
        try:
            _status()
            choice = ask_choice(ask, "what would you like to do?", MENU)
            if choice == MENU[0]:
                _dispatch(_parse_args([]), ask)
            elif choice == MENU[1]:
                _choose_files(ask)
            elif choice == MENU[2]:
                _manage_assignments(ask)
            elif choice == MENU[3]:
                _run_due_now(ask)
            elif choice == MENU[4]:
                _setup_login(ask)
            elif choice == MENU[5]:
                _install_scheduler()
            elif choice == MENU[6]:
                if ask_confirm(ask, "remove the hourly worker? [y/N]", default=False):
                    _remove_scheduler()
            elif choice == MENU[7]:
                _open_folder(config.INBOX_DIR)
            else:
                return 0
        except MissingInput as exc:
            console.blank()
            console.error(str(exc))
            return 2
        except KeyboardInterrupt:
            console.blank()
            return 130
        except (UnknownLayout, ValueError, FileNotFoundError,
                RuntimeError, sqlite3.Error, requests.RequestException) as exc:
            console.blank()
            console.error(str(exc))


def _status() -> None:
    """Live state under the banner: what is waiting, and whether the worker runs."""
    files = len(scan_folder(Path(config.INBOX_DIR)))
    pending = sum(1 for row in assignments.list_all()
                  if row["status"] in (assignments.PENDING, assignments.RUNNING))
    worker = scheduler.installed()
    worker_text = "installed" if worker else ("not installed" if worker is False else "unknown")
    console.section("Status")
    console.field("Inbox", f"{files} file(s)")
    console.field("Pending", f"{pending} assignment(s)")
    console.field("Worker", worker_text)
    console.field("Last trunk", str(state.get("last_trunk") or "not chosen yet"))


def _choose_files(ask) -> int:
    """Let the user point at a file or folder instead of the inbox."""
    answer = str(ask("file or folder to process (blank to go back)")).strip().strip('"')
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


def _setup_login(ask) -> int:
    """Save portal credentials to .env and test the login."""
    console.section("Portal login")
    current = config.USERNAME
    prompt = f"portal username [{current}]" if current else "portal username"
    username = str(ask(prompt)).strip() or current
    if not username:
        raise ValueError("a username is required")
    password = ask_secret(ask, "portal password")
    if not password:
        raise ValueError("a password is required")
    config.save_credentials(username, password)
    console.ok(f"saved credentials to {config.ENV_FILE}")
    with Portal() as portal:
        portal.login()
    console.ok("the login works")
    return 0


def _open_folder(folder) -> int:
    """Open a folder in Explorer so a non-technical user can find their files."""
    target = Path(folder)
    target.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        subprocess.run(["explorer", str(target)], check=False)
    else:
        console.field("Folder", str(target))
    return 0


def _assignment_option(row) -> str:
    return (f"{row['id']}  {display_utc(row['run_at'])}  {row['deck_name']} #{row['deck_id']} -> "
            f"{row['trunk_name']}")


def _manage_assignments(ask) -> int:
    """List pending jobs and cancel one through a selector (no typing ids)."""
    _list_assignments()
    rows = [row for row in assignments.list_all()
            if row["status"] in (assignments.PENDING, assignments.RUNNING)]
    if not rows:
        return 0
    options = [_assignment_option(row) for row in rows] + ["Back"]
    chosen = ask_choice(ask, "cancel which assignment?", options)
    if chosen == "Back" or chosen not in options:
        return 0
    row = rows[options.index(chosen)]
    if ask_confirm(ask, f"cancel assignment {row['id']}? [y/N]", default=False):
        return _cancel_assignment(row["id"])
    return 0


def _install_scheduler() -> int:
    scheduler.install()
    console.ok("installed the hourly worker")
    return 0


def _remove_scheduler() -> int:
    scheduler.remove()
    console.ok("removed the hourly worker")
    return 0


def _run_due_now(ask) -> int:
    """Show what is due and assign it only after confirmation."""
    due = assignments.due(assignments.now_utc())
    if not due:
        console.ok("no assignments are due")
        return 0
    console.section("Due now")
    for job in due:
        console.bullet(f"deck {job['deck_id']} -> '{job['trunk_name']}'  "
                       f"{console.dim(display_utc(job['run_at']))}")
    if not ask_confirm(ask, f"assign {len(due)} deck(s) now? [y/N]", default=False):
        return 0
    with Portal() as portal:
        results = run_due(portal)
    return report_results(results)


def _list_assignments() -> int:
    """Show the queue so a wrong schedule is visible before it fires."""
    rows = assignments.list_all()
    if not rows:
        console.ok("no scheduled assignments")
        return 0
    console.section("Scheduled assignments")
    console.line(console.dim(f"  {'ID':>4}  {'RUN AT (UTC)':<20}  {'STATUS':<9}  "
                             f"{'DECK':<36}  TRUNK"))
    for row in rows:
        status = row["status"]
        colour = {"done": console.green, "pending": console.yellow,
                 "running": console.cyan, "failed": console.red}.get(status, console.dim)
        deck = f"{row['deck_name']} #{row['deck_id']}"
        console.line(
            f"  {row['id']:>4}  {display_utc(row['run_at']):<20}  "
            f"{colour(f'{status:<9}')}  {_short(deck, 36):<36}  "
            f"{_short(row['trunk_name'], 24)}"
        )
        if row["last_error"]:
            console.line(f"        {console.dim(row['last_error'])}")
    return 0


def _short(value, width: int) -> str:
    """Clip a name so a row never wraps."""
    text = str(value or "")
    return text if len(text) <= width else text[: width - 3] + "..."


def _cancel_assignment(job_id: int) -> int:
    """Cancel a pending/running assignment by id."""
    if assignments.cancel(job_id):
        console.ok(f"cancelled assignment {job_id}")
        return 0
    console.error(f"assignment {job_id} not found or already finished")
    return 1


def _validate_cli_flags(args: argparse.Namespace) -> None:
    """Validate CLI flag formats up front before touching the inbox or portal."""
    if args.billing_cycle is not None:
        parse_billing_cycle(args.billing_cycle)
    if args.effective_date:
        to_iso(args.effective_date)
    if args.assign_date:
        require_date(args.assign_date)
    if args.assign_now and args.assign_date:
        raise ValueError("use either --assign-now or --assign-date, not both")
    if args.no_assign and (args.assign_now or args.assign_date):
        raise ValueError("--no-assign cannot be combined with --assign-now or --assign-date")


def _run_scheduled() -> int:
    """The worker entry point: assign every due deck, then report."""
    with Portal() as portal:
        results = run_due(portal)
    return report_results(results)


def _run_and_schedule(portal, trunk: dict, carrier: str, conversion, ask,
                      args) -> PublishResult:
    """Show the run log, create + upload, then offer the separate assignment step."""
    deck_name = build_deck_name(str(trunk["name"]), conversion.effective_date)
    print_report(trunk, carrier, deck_name, conversion)

    if not conversion.written_paths:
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

    schedule_after_upload(
        portal,
        deck_id=result.deck_id,
        deck_name=deck_name,
        trunk=trunk,
        effective_date=conversion.effective_date,
        ask=ask,
        assign_date=args.assign_date,
        assign_now=args.assign_now,
    )
    return result


def _confirm_warnings(conversion, ask) -> bool:
    """Warnings never block silently: ask before a live upload (proceed if non-interactive)."""
    warnings = [issue for issue in conversion.issues if issue.level == "warn"]
    if not warnings:
        return True
    try:
        return ask_confirm(
            ask, f"{len(warnings)} warning(s) - proceed with the upload? [y/N]", default=False)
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
        shutil.move(str(source), str(dest))
        moved.append(dest.name)
    if moved:
        console.field("Archived", f"{len(moved)} file(s) -> {target.name}\\")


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
    parser.add_argument("--assign-now", action="store_true",
                        help="assign the deck immediately after upload, no prompt")
    parser.add_argument("--no-assign", action="store_true",
                        help="stop after upload and never schedule an assignment")
    parser.add_argument("--run-scheduled", action="store_true",
                        help="worker mode: assign every due deck and exit")
    parser.add_argument("--menu", action="store_true",
                        help="show the interactive control panel")
    parser.add_argument("--install-scheduler", action="store_true",
                        help="install the hourly worker and exit")
    parser.add_argument("--remove-scheduler", action="store_true",
                        help="remove the hourly worker and exit")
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
