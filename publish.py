"""Creating the deck on the switch and putting the converted CSV(s) on it.

The only module besides ``portal.py`` that talks to the portal, and it never invents a deck name
or an upload path of its own - the caller passes them in.
"""
from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import requests

import config
from prompting import ask_choice
from ui import console

if TYPE_CHECKING:
    from domain import Conversion
    from prompting import Ask


@dataclass
class PublishResult:
    """The CLI exit code plus the deck that was written, so assignment can follow."""

    exit_code: int
    deck_id: int | None = None
    created: bool = False


def publish(portal, *, deck_name: str, carrier_name: str, trunk_name: str,
            conversion: "Conversion", ask: "Ask") -> PublishResult:
    """Find-or-create the deck, upload every converted file, and report the outcome."""
    if not conversion.written_paths:
        return PublishResult(1)

    console.section("Publishing to the switch")
    target = _reuse_or_create(portal, deck_name, carrier_name, trunk_name, ask,
                              len(conversion.written_paths))
    if target is None:
        console.blank()
        console.field("Result", console.yellow("aborted - no duplicate deck created"))
        return PublishResult(0)
    deck_id, created = target

    failures = _upload_all(portal, deck_id, conversion.written_paths)
    if failures:
        console.blank()
        console.field("Result", console.red(f"finished with {failures} upload failure"
                                            f"{'s' * (failures != 1)}"))
        if created:
            remove_orphan(portal, deck_id, deck_name)
        return PublishResult(1, deck_id, created)

    console.blank()
    console.field("Result", console.green(f"{console.glyphs.ok} done"))
    return PublishResult(0, deck_id, created)


# --------------------------------------------------------------------------- #
# deck                                                                         #
# --------------------------------------------------------------------------- #
def _reuse_or_create(portal, deck_name: str, carrier_name: str, trunk_name: str,
                     ask: "Ask", file_count: int) -> tuple[int, bool] | None:
    """``(deck_id, created)``, or ``None`` when the human aborts on an existing name."""
    existing = portal.find_deck_id(deck_name)
    if existing is not None:
        console.warn(f"a deck named '{deck_name}' already exists (id {existing})")
        if callable(getattr(ask, "select", None)):
            choice = ask_choice(
                ask,
                f"upload {file_count} file(s) into existing deck {existing} or abort?",
                ["Reuse existing deck", "Abort"],
            )
            reuse = choice in ("Reuse existing deck", "1")
        else:
            answer = ask(f"upload {file_count} file(s) into it (r) or abort (a)?")
            reuse = str(answer).strip().lower() in ("r", "reuse")
        if not reuse:
            return None
        console.field("Deck", console.bold(f"reusing {existing}"))
        return existing, False

    response = portal.create_rate_deck(
        deck_name,
        description=carrier_name or trunk_name,
        lrn_billing=True,
    )
    deck_id = int(response["id"])
    store_response(response)
    console.ok(f"created deck {deck_id} {console.dim(console.glyphs.dot)} "
               f"{response.get('name', deck_name)}")
    return deck_id, True


def remove_orphan(portal, deck_id: int, deck_name: str) -> None:
    """Delete the deck we just created when no file made it onto it."""
    try:
        if portal.delete_rate_deck(deck_id):
            console.ok(f"removed the empty deck {deck_id} ('{deck_name}') - nothing left orphaned")
        else:
            console.warn(f"deck {deck_id} ('{deck_name}') was created but is empty - "
                         f"delete it on the switch", stream=sys.stderr)
    except (RuntimeError, requests.RequestException) as exc:
        console.warn(f"deck {deck_id} ('{deck_name}') is empty and could not be removed: {exc}",
                     stream=sys.stderr)


# --------------------------------------------------------------------------- #
# upload                                                                       #
# --------------------------------------------------------------------------- #
def _upload_all(portal, deck_id: int, paths: list[Path]) -> int:
    """Upload each file into the deck; return how many failed."""
    failures = 0
    for path in paths:
        with console.spinner(f"uploading {path.name}"):
            result = portal.upload_rate_deck(deck_id, path)
        if result.get("ok"):
            imported = result.get("imported", 0)
            errors = result.get("errors", 0)
            note = f"{errors} rejected" if errors else ""
            console.ok(f"{path.name} {console.dim(console.glyphs.dot)} {imported:,} rates")
            if note:
                console.warn(f"{path.name} {console.dim(console.glyphs.dot)} {note}")
        else:
            failures += 1
            console.fail(f"FAILED: {result.get('error') or result.get('state') or 'unknown error'}"
                         f" {console.dim(f'({path.name})')}")
    return failures


def store_response(response: dict) -> None:
    """Append the switch's deck-creation response to the audit log."""
    config.append_jsonl(config.DECK_RESPONSES, response)
