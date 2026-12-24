"""Interactive CLI control panel: menu loop, inbox picker and assignment actions.

Moved out of ``dumm_e.py``. Conversion runs are dispatched back through ``dumm_e`` so the
entrypoint's conversion flow stays the single conversion path.
"""
from __future__ import annotations

import datetime as dt
import os
import shutil
import sqlite3
import subprocess
import time
from pathlib import Path

import requests

import assignments
import config
import panel
import scheduler
import state
from cli_status import _install_scheduler, _remove_scheduler, _test_worker
from dates import display_local, display_utc
from domain import Cancelled, MissingInput, UnknownLayout
from inputs import scan_folder
from portal import Portal
from prompting import ask_choice, ask_confirm, ask_many
from scheduling import ask_for_instant
from ui import console
from worker import report_results, report_rollback, rollback_job, run_due


def _dispatch_main(argv, ask):
    from dumm_e import _dispatch, _parse_args

    return _dispatch(_parse_args(argv), ask)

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


def menu_items() -> tuple[tuple[str, tuple[str, ...]], ...]:
    """The panel rows for this host - Open Folders only where a file manager exists."""
    if _open_folder_available():
        return MENU
    return tuple(item for item in MENU if item[1][0] != "folders")


def _open_folder_available() -> bool:
    """True when there is something that can actually open a folder."""
    return bool(shutil.which("explorer" if os.name == "nt" else "xdg-open"))


def _menu(ask) -> int:
    """Run the control panel."""
    return _menu_loop(ask)


def _menu_loop(ask) -> int:
    """The panel loop itself."""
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
    """Run the self-check, or install/remove the systemd worker."""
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
        _dispatch_main([], ask)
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
    return _dispatch_main([str(path) for path in picked], ask)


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
    return _dispatch_main([str(file) for file in files], ask)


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

