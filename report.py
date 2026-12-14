"""The run log shown before anything is created on the switch."""
from __future__ import annotations

import sys
from typing import TYPE_CHECKING

from ui import INDENT, console
from validator import format_rows

if TYPE_CHECKING:
    from diff import DeckDiff
    from domain import Conversion


def print_report(trunk: dict, carrier_name: str, deck_name: str | None,
                 conversion: "Conversion") -> None:
    """What is about to happen: trunk, deck name, files, rows and every check."""
    g = console.glyphs
    console.heading("Run Summary")

    console.field("Trunk", console.bold(str(trunk["name"])), carrier_name)
    console.field("Deck name", deck_name or console.yellow("needs an effective date"))
    console.field("Effective", conversion.effective_date or console.yellow("not set"))
    console.field("LRN billing", console.green(f"{g.ok} on"))

    rows = f"{conversion.rows:,}" + (" (merged)" if conversion.merged else "")
    files = len(conversion.written_paths)
    console.field("Files", f"{files} converted" if files else console.yellow("no files written"))
    for path in conversion.written_paths:
        console.bullet(path.name)
    console.field("Rows", rows)

    if not _print_preview(conversion):
        # No preview was drawn, so keep the usual spacing before the checks section.
        console.blank()
    _print_checks(conversion)


def print_diff(deck_diff: "DeckDiff") -> None:
    """Show how the new deck differs from the one the trunk is running right now."""
    console.heading("Rate Diff vs Active Deck")
    if not deck_diff.comparable:
        console.field("Active deck", console.dim("none assigned - nothing to compare"))
        return
    console.field("Active deck", f"#{deck_diff.active_deck_id}",
                  f"{deck_diff.active_prefixes:,} prefixes")
    console.field("New prefixes", f"{deck_diff.new_prefixes:,}",
                  console.green(f"{deck_diff.increased:,} rate(s) up")
                  if deck_diff.increased else "")
    console.field("Removed", f"{deck_diff.removed_prefixes:,}",
                  console.red(f"{deck_diff.decreased:,} rate(s) down")
                  if deck_diff.decreased else "")
    console.field("Changed", f"{deck_diff.changed_prefixes:,} prefixes",
                  f"{deck_diff.prefix_ratio:.0%} of the active deck")
    if deck_diff.largest_moves:
        console.blank()
        console.line(f"{INDENT}{console.dim('largest moves (new deck vs active deck):')}")
        console.table(("PREFIX", "FIELD", "ACTIVE", "NEW", "CHANGE"),
                      deck_diff.largest_moves)
    else:
        console.line(f"{INDENT}{console.dim('no rate changes on shared prefixes')}")
    console.blank()


def _print_preview(conversion: "Conversion") -> bool:
    """Show the first few converted rows, so the human can see what is about to go live.

    A row count is not reviewable; on live billing infrastructure the prefixes and rates are
    the only part worth a human's eyes before the upload. Returns whether anything was drawn,
    so the caller can keep the following section from colliding with it.
    """
    preview = getattr(conversion, "preview", None)
    if not preview:
        return False
    console.blank()
    console.line(f"{INDENT}{console.dim('first rows, exactly as uploaded:')}")
    console.table(("PREFIX", "DEST", "INTER", "INTRA", "INDET", "INIT/INC"),
                  ((row[0], row[1], row[2], row[3], row[4],
                    f"{row[6]}/{row[7]}") for row in preview))
    if conversion.rows > len(preview):
        console.line(f"{INDENT}{INDENT}{console.dim(f'... and {conversion.rows - len(preview):,} more')}")
    console.blank()
    return True


def _print_checks(conversion: "Conversion") -> None:
    errors = [issue for issue in conversion.issues if issue.level == "error"]
    warnings = [issue for issue in conversion.issues if issue.level == "warn"]

    if not conversion.issues:
        console.field("Checks", console.green(f"{console.glyphs.ok} passed"))
        return

    console.field("Checks", _counts(errors, warnings))
    for issue in conversion.issues:
        text = f"{issue.code}: {issue.message}{_rows(issue)}"
        if issue.level == "error":
            console.fail(text)
        else:
            console.warn(text)


def _counts(errors: list, warnings: list) -> str:
    g = console.glyphs
    parts = []
    if errors:
        parts.append(console.red(f"{g.fail} {len(errors)} error{'s' * (len(errors) != 1)}"))
    if warnings:
        parts.append(console.yellow(f"{g.warn} {len(warnings)} warning{'s' * (len(warnings) != 1)}"))
    return f"  {console.dim(g.dot)}  ".join(parts)


def _rows(issue) -> str:
    formatted = format_rows(issue.rows)
    return f"  {formatted}" if formatted else ""


def print_first_error(issues) -> None:
    """Explain why nothing was uploaded (stderr: this run stops here)."""
    errors = [issue for issue in issues if issue.level == "error"]
    reason = errors[0] if errors else None
    console.blank(stream=sys.stderr)
    console.fail("conversion failed - " + (f"{reason.code}: {reason.message}" if reason
                                           else "no files written"), stream=sys.stderr)
    console.line(f"{INDENT}{console.dim('nothing was uploaded.')}", stream=sys.stderr)
