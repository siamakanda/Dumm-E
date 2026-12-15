"""Control-panel views: status, deck history, trunk status and assignment rows.

Kept out of ``dumm_e.py`` so the CLI module is argument parsing and dispatch, not presentation.
Nothing here writes: the views only read local state and (when asked) the portal.
"""
from __future__ import annotations

import json
from pathlib import Path

import config
from dates import display_local, display_utc
from ui import LABEL_WIDTH, console


def short(value, width: int) -> str:
    """Clip a name so a row never wraps."""
    text = str(value or "")
    return text if len(text) <= width else text[: width - 3] + "..."


def status_row(label: str, value, right: str) -> str:
    """``Label   value`` with the label column aligned and a counter or badge on the right."""
    head = f"{console.dim(label.ljust(LABEL_WIDTH))}{value}"
    return console.split_content(head, right) if right else head


def count_value(count: int, noun: str, empty: str) -> str:
    """``2 file(s)`` in bold, or a dim placeholder when the count is zero."""
    return console.bold(f"{count} {noun}") if count else console.dim(empty)


def paint_health(level: str, message: str) -> str:
    """Colour and glyph by health, so a dead worker never looks like a live one."""
    glyph = {"ok": console.glyphs.ok, "warn": console.glyphs.warn,
             "fail": console.glyphs.fail}.get(level, console.glyphs.dot)
    paint = {"ok": console.green, "warn": console.yellow, "fail": console.red}.get(
        level, console.dim)
    return paint(f"{glyph} {message}")


def worker_line(level: str, state_now: dict) -> str:
    """The health sentence with its glyph, coloured by level - the badge carries the verdict."""
    return paint_health(level, state_now.get("worker_message") or "unknown")


def badge_text(level: str) -> str:
    return {"ok": "OK", "warn": "WARN", "fail": "FAIL"}.get(level, "N/A")


def short_time(iso: str) -> str:
    """ISO -> ``12/08/2026 22:00`` in this machine's zone, for the Next Run line."""
    return display_local(iso)


def assignment_note(state_now: dict) -> str:
    """Pending count, plus failures first when there are any - they need the human."""
    failed = state_now.get("failed") or 0
    pending = state_now.get("pending") or 0
    parts = []
    if failed:
        parts.append(f"{failed} Failed")
    if pending:
        parts.append(f"{pending} Pending")
    return "  ".join(parts)


def menu_notes(state_now: dict) -> dict[str, str]:
    """The right-hand column, keyed by action so adding a menu row cannot shift the others."""
    return {
        "convert": f"Inbox: {state_now['files']} file(s)" if state_now["files"] else "",
        "assignments": assignment_note(state_now),
        "worker": state_now["worker_text"],
    }


def paint_status(state_now: dict) -> None:
    """Live state in a boxed panel: what is waiting, and whether the worker is actually running."""
    worker = state_now.get("worker")
    files = state_now["files"]
    pending = state_now["pending"]
    level = state_now.get("worker_level", "unknown")

    rows = [
        status_row("Inbox", count_value(files, "file(s)", "empty"), f"({files})"),
        status_row("Pending", count_value(pending, "assignment(s)", "none"), f"({pending})"),
        status_row("Worker", worker_line(level, state_now),
                   console.badge(badge_text(level), level)),
    ]
    failed = state_now.get("failed") or 0
    if failed:
        # A failed assignment is only recoverable if the human knows it happened.
        rows.append(status_row("Failed", console.red(f"{failed} assignment(s) need attention"),
                               console.badge("FAIL", "fail")))
    if worker and worker.get("next_run"):
        rows.append(status_row("Next Run", console.dim(short_time(worker["next_run"])), ""))
    last_trunk = state_now.get("last_trunk")
    rows.append(status_row("Last Trunk", console.bold(str(last_trunk)) if last_trunk
                           else console.dim("not chosen yet"), ""))
    if worker and worker.get("interactive_only"):
        rows.append("")
        rows.append(f"{console.cyan(console.glyphs.info)} "
                    f"{console.dim('Worker only runs while you are logged in')}")
    console.panel("Status", rows)


def deck_records() -> list[dict]:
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


def deck_history() -> None:
    """Every deck created from here, oldest first, straight from the switch's own responses."""
    records = deck_records()
    if not records:
        console.ok("No Decks Created Yet")
        return
    console.section("Deck History")
    console.line(f"{console.dim(f'{len(records):,} deck(s), oldest first')}")
    console.table(
        ("ID", "DECK", "LRN", "CREATED"),
        ((str(r.get("id", "?")), short(r.get("name", "?"), 40),
          "lrn" if r.get("lrn_billing") else "",
          display_local(r.get("created_at", ""))) for r in records),
    )


def trunk_status(portal_factory) -> None:
    """What every trunk is assigned right now - and whether that deck still exists."""
    with portal_factory() as portal:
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
        rows.append((short(trunk["name"], 30), str(trunk.get("tech_prefix") or "-"), assigned))

    console.section("Trunk Status")
    console.table(("TRUNK", "PREFIX", "ASSIGNED DECK"), rows)
    broken = sum(1 for trunk in trunks
                 if trunk.get("rate_deck_id") and trunk["rate_deck_id"] not in decks)
    if broken:
        console.warn(f"{broken} trunk(s) point at a deck that no longer exists")


def whats_live(portal_factory) -> None:
    """One screen answering "what is on the switch": our decks, and what each trunk points at."""
    deck_history()
    trunk_status(portal_factory)


def assignment_cells(row) -> tuple[str, ...]:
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
        short(f"{row['deck_name']} #{row['deck_id']}", 36),
        short(row["trunk_name"], 24),
    )
