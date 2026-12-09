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
import scheduler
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
from pipeline import convert_files
from portal import Portal
from prompting import ask_choice, ask_confirm, ask_many, make_ask as _make_ask
from publish import PublishResult, publish
from report import print_first_error, print_report
from trunks import choose_trunk
from ui import APP_NAME, APP_VERSION, INDENT, LABEL_WIDTH, console
from validator import has_errors

__all__ = ["main", "Portal", "_make_ask"]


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

    if args.status:
        # A monitoring probe: plain lines, no banner, no prompt, no portal login.
        return _status()

    ask = _make_ask()

    if args.menu or _wants_menu(argv):
        return _menu(ask)

    if args.run_scheduled:
        # The worker is headless: its output is a log somebody reads hours later, so every run
        # gets one timestamped line instead of another banner. Without this, `logs/scheduler.log`
        # is a wall of identical boxes with no way to tell when anything happened.
        return _run_scheduled_logged()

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
    except (MissingInput, UnknownLayout, ValueError, FileNotFoundError,
            RuntimeError, sqlite3.Error, requests.RequestException) as exc:
        console.blank()
        console.error(str(exc))
        return 2
    except KeyboardInterrupt:
        console.blank()
        console.error("cancelled")
        return 130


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
                    args.version, args.status, args.dry_run))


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
        )
        result = _run_and_schedule(portal, trunk, carrier, conversion, ask, args)
    if result.exit_code == 0 and result.deck_id is not None:
        _archive_sources(inputs)
    return result.exit_code


def _dry_run(args: argparse.Namespace, inputs, ask) -> int:
    """Convert, validate and write, then stop before any portal side effect."""
    trunk_name = str(args.trunk or "DRY RUN")
    trunk = {"name": trunk_name, "id": None}
    conversion = convert_files(
        inputs,
        billing_cycle=args.billing_cycle,
        ask=ask,
        merge=args.merge,
        effective_date=args.effective_date,
        out_dir=args.out_dir,
    )
    print_report(trunk, "", build_deck_name(trunk_name, conversion.effective_date), conversion)
    if has_errors(conversion.issues) or not conversion.written_paths:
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
    """Interactive control panel: run an action, then come back to a freshly painted screen."""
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
        except (UnknownLayout, ValueError, FileNotFoundError,
                RuntimeError, sqlite3.Error, requests.RequestException) as exc:
            console.blank()
            console.error(str(exc))
            console.pause()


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


def _paint_health(level: str, message: str) -> str:
    """Colour and glyph by health, so a dead worker never looks like a live one."""
    glyph = {"ok": console.glyphs.ok, "warn": console.glyphs.warn,
             "fail": console.glyphs.fail}.get(level, console.glyphs.dot)
    paint = {"ok": console.green, "warn": console.yellow, "fail": console.red}.get(
        level, console.dim)
    return paint(f"{glyph} {message}")


def _menu_notes(state_now: dict) -> dict[str, str]:
    """The right-hand column, keyed by action so adding a menu row cannot shift the others."""
    return {
        "convert": f"Inbox: {state_now['files']} file(s)" if state_now["files"] else "",
        "assignments": _assignment_note(state_now),
        "worker": state_now["worker_text"],
    }


def _assignment_note(state_now: dict) -> str:
    """Pending count, plus failures first when there are any - they need the human."""
    failed = state_now.get("failed") or 0
    pending = state_now.get("pending") or 0
    parts = []
    if failed:
        parts.append(f"{failed} Failed")
    if pending:
        parts.append(f"{pending} Pending")
    return "  ".join(parts)


def _paint_status(state_now: dict) -> None:
    """Live state in a boxed panel: what is waiting, and whether the worker is actually running."""
    worker = state_now.get("worker")
    files = state_now["files"]
    pending = state_now["pending"]
    level = state_now.get("worker_level", "unknown")

    rows = [
        _status_row("Inbox", _count_value(files, "file(s)", "empty"), f"({files})"),
        _status_row("Pending", _count_value(pending, "assignment(s)", "none"), f"({pending})"),
        _status_row("Worker", _worker_line(level, state_now),
                    console.badge(_badge_text(level), level)),
    ]
    failed = state_now.get("failed") or 0
    if failed:
        # A failed assignment is only recoverable if the human knows it happened.
        rows.append(_status_row("Failed", console.red(f"{failed} assignment(s) need attention"),
                                console.badge("FAIL", "fail")))
    if worker and worker.get("next_run"):
        rows.append(_status_row("Next Run", console.dim(_short_time(worker["next_run"])), ""))
    last_trunk = state_now.get("last_trunk")
    rows.append(_status_row("Last Trunk", console.bold(str(last_trunk)) if last_trunk
                            else console.dim("not chosen yet"), ""))
    if worker and worker.get("interactive_only"):
        rows.append("")
        rows.append(f"{console.cyan(console.glyphs.info)} "
                    f"{console.dim('Worker only runs while you are logged in')}")
    console.panel("Status", rows)


def _count_value(count: int, noun: str, empty: str) -> str:
    """``2 file(s)`` in bold, or a dim placeholder when the count is zero."""
    return console.bold(f"{count} {noun}") if count else console.dim(empty)


def _worker_line(level: str, state_now: dict) -> str:
    """The health sentence with its glyph, coloured by level - the badge carries the verdict."""
    return _paint_health(level, state_now.get("worker_message") or "unknown")


def _status_row(label: str, value, right: str) -> str:
    """``Label   value`` with the label column aligned and a counter or badge on the right."""
    head = f"{console.dim(label.ljust(LABEL_WIDTH))}{value}"
    return console.split_content(head, right) if right else head


def _badge_text(level: str) -> str:
    return {"ok": "OK", "warn": "WARN", "fail": "FAIL"}.get(level, "N/A")


def _short_time(iso: str) -> str:
    """ISO -> ``12/08/2026 22:00`` in this machine's zone, for the Next Run line.

    ``schtasks`` reports local time without a zone marker, systemd reports genuine UTC, and
    ``display_local`` handles both without applying an offset twice.
    """
    return display_local(iso)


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
    """What every trunk is assigned right now - and whether that deck still exists.

    A deck can be deleted on the switch while a trunk keeps pointing at its id, so the id
    alone proves nothing. This cross-checks each trunk against the live deck list.
    """
    with Portal() as portal:
        trunks = [t for t in portal.list_trunks() if t.get("name")]
        decks = {d["deck_id"]: d.get("status") for d in portal.list_decks()}
    if not trunks:
        console.ok("No trunks on the portal")
        return

    rows = []
    for trunk in trunks:
        deck_id = trunk.get("rate_deck_id")
        if not deck_id:
            assigned = console.dim("nothing assigned")
        elif deck_id not in decks:
            assigned = console.red(f"#{deck_id} deleted")
        elif decks[deck_id] == "disabled":
            assigned = console.yellow(f"#{deck_id} disabled")
        else:
            assigned = console.green(f"#{deck_id} live")
        rows.append((_short(trunk["name"], 30), str(trunk.get("tech_prefix") or "-"), assigned))

    console.section("Trunk Status")
    console.table(("TRUNK", "PREFIX", "ASSIGNED DECK"), rows)
    broken = sum(1 for trunk in trunks
                 if trunk.get("rate_deck_id") and trunk["rate_deck_id"] not in decks)
    if broken:
        console.warn(f"{broken} trunk(s) point at a deck that no longer exists")


def _deck_records() -> list[dict]:
    """Every deck the switch ever returned, read back from data/deck_responses.jsonl."""
    path = Path(config.DECK_RESPONSES)
    if not path.is_file():
        return []
    records = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return records


def _deck_history() -> None:
    """Recently created decks, newest last, straight from the switch's own responses."""
    records = _deck_records()[-10:]
    if not records:
        console.ok("No Decks Created Yet")
        return
    console.section("Deck History")
    console.table(
        ("ID", "DECK", "LRN", "CREATED"),
        ((str(r.get("id", "?")), _short(r.get("name", "?"), 40),
          "lrn" if r.get("lrn_billing") else "",
          display_local(r.get("created_at", ""))) for r in records),
    )


def _choose_files(ask) -> int:
    """Let the user point at a file or folder instead of the inbox."""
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
    """One screen answering "what is on the switch": our decks, and what each trunk points at.

    These were two menu entries, and neither was self-explanatory alone. Together they are the
    two halves of one question - what did we upload, and is it actually live on the trunk.
    """
    _deck_history()
    _trunk_status()


def _open_folder(folder) -> int:
    """Open the folder in the host's file manager; print the path when there isn't one.

    On a server there is usually no desktop to open, so the path is the honest answer.
    """
    target = Path(folder)
    target.mkdir(parents=True, exist_ok=True)
    opener = "explorer" if os.name == "nt" else "xdg-open"
    if shutil.which(opener):
        subprocess.run([opener, str(target)], check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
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


def _status() -> int:
    """A plain-language worker probe for scripts and SSH, without the panel or a login."""
    status = scheduler.task_status()
    level, message = scheduler.worker_health(status)
    console.line(f"Worker: {message}")
    if status:
        if status.get("next_run"):
            console.line(f"Next run: {display_local(status['next_run'])}")
        if status.get("interval_minutes"):
            console.line(f"Interval: {worker_schedule.label(status['interval_minutes'])}")
    return 0 if level == "ok" else 1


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


def _assignment_cells(row) -> tuple[str, ...]:
    """One table row, with the status as a colour-coded badge (glyph plus colour)."""
    status = str(row["status"])
    g = console.glyphs
    glyph, colour = {
        "done": (g.ok, console.green),
        "pending": (g.dot, console.yellow),
        "running": (g.pointer, console.cyan),
        "failed": (g.fail, console.red),
    }.get(status, (g.dot, console.dim))
    return (
        str(row["id"]),
        display_utc(row["run_at"]),
        colour(f"{glyph} {status}"),
        _short(f"{row['deck_name']} #{row['deck_id']}", 36),
        _short(row["trunk_name"], 24),
    )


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


def _run_scheduled() -> int:
    """The worker entry point: assign every due deck, then report."""
    with Portal() as portal:
        results = run_due(portal)
    return report_results(results)


def _run_scheduled_logged() -> int:
    """The worker as a log line: ``2026-12-09 03:00:01  ran  1 assigned  exit 0``.

    Deliberately not the interactive presentation. A headless run has no reader at the time it
    happens; its output is read later to answer "when did this last run, and did it work", so a
    timestamp and a result on one line beat a box that repeats identically forever.
    """
    stamp = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        with Portal() as portal:
            results = run_due(portal)
    except (MissingInput, ValueError, RuntimeError, sqlite3.Error,
            requests.RequestException) as exc:
        console.line(f"{stamp}  failed  {console.reason(exc)}")
        return 1
    except KeyboardInterrupt:
        console.line(f"{stamp}  interrupted")
        return 130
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


def _run_and_schedule(portal, trunk: dict, carrier: str, conversion, ask,
                      args) -> PublishResult:
    """Show the run log, create + upload, then offer the separate assignment step."""
    deck_name = build_deck_name(str(trunk["name"]), conversion.effective_date)
    print_report(trunk, carrier, deck_name, conversion)

    # Gate on errors, not on files. "We wrote something" is not the same claim as "it is valid",
    # and publishing is what makes it live on the switch.
    if has_errors(conversion.issues) or not conversion.written_paths:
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
        shutil.move(str(source), str(dest))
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
    parser.add_argument("--run-scheduled", action="store_true",
                        help="worker mode: assign every due deck and exit")
    parser.add_argument("--test-worker", action="store_true",
                        help="self-check the worker (scheduler, schedule, queue, login) and exit")
    parser.add_argument("--status", action="store_true",
                        help="print worker health and next run, then exit")
    parser.add_argument("--version", action="store_true",
                        help="print the version and exit")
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
