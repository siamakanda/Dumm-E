"""The run log shown before anything is created on the switch."""
from __future__ import annotations

import sys
from typing import TYPE_CHECKING

from ui import INDENT, console

if TYPE_CHECKING:
    from domain import Conversion


def print_report(trunk: dict, carrier_name: str, deck_name: str | None,
                 conversion: "Conversion") -> None:
    """What is about to happen: trunk, deck name, files, rows and every check."""
    g = console.glyphs
    console.heading("Run summary")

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

    _print_checks(conversion)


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
    if not issue.rows:
        return ""
    shown = ", ".join(str(row) for row in issue.rows[:10])
    more = ", ..." if len(issue.rows) > 10 else ""
    return f"  (rows {shown}{more})"


def print_first_error(issues) -> None:
    """Explain why nothing was uploaded (stderr: this run stops here)."""
    errors = [issue for issue in issues if issue.level == "error"]
    reason = errors[0] if errors else None
    console.blank(stream=sys.stderr)
    console.fail("conversion failed - " + (f"{reason.code}: {reason.message}" if reason
                                           else "no files written"), stream=sys.stderr)
    console.line(f"{INDENT}{console.dim('nothing was uploaded.')}", stream=sys.stderr)
