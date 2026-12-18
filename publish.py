"""Creating the deck on the switch and putting the converted CSV(s) on it.

The only module besides ``portal.py`` that talks to the portal, and it never invents a deck name
or an upload path of its own - the caller passes them in.
"""
from __future__ import annotations

import csv
import datetime as dt
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import requests

import config
import deck_ownership
import operations
from domain import MissingInput
from prompting import ask_choice
from ui import INDENT, console

if TYPE_CHECKING:
    from domain import Conversion
    from prompting import Ask


@dataclass
class PublishResult:
    """The CLI exit code plus the deck that was written, so assignment can follow."""

    exit_code: int
    deck_id: int | None = None
    created: bool = False
    # True when the switch accepted fewer rates than we sent. The deck is deliberately left in
    # place: it is not empty, and deleting it would destroy the evidence of the partial import.
    partial: bool = False
    # True when the switch explicitly reported it did not push a reload, so the change is stored
    # but may not be live. Not a failure: the deck exists, and a re-run would duplicate it.
    reload_pending: bool = False


@dataclass
class _UploadOutcome:
    """How the uploads went: hard failures, incomplete files, and rows that actually landed."""

    failures: int = 0
    partial: int = 0
    landed: int = 0
    imported_rows: int = 0

    @property
    def clean(self) -> bool:
        return self.failures == 0 and self.partial == 0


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
    deck_id, created, reload_pending = target

    outcome = _upload_all(portal, deck_id, conversion.written_paths)
    if outcome.failures:
        console.blank()
        console.field("Result", console.red(f"finished with {outcome.failures} upload failure"
                                            f"{'s' * (outcome.failures != 1)}"))
        if created and outcome.landed == 0:
            remove_orphan(portal, deck_id, deck_name)
        elif created:
            # Earlier files landed. Deleting the deck would destroy their rates and the evidence
            # of the partial upload, exactly as the partial-import path deliberately avoids.
            console.warn(f"deck {deck_id} was kept - {outcome.landed} file(s) already landed "
                         f"({outcome.imported_rows:,} rate(s) reported)")
        return PublishResult(1, deck_id, created, partial=outcome.imported_rows > 0,
                             reload_pending=reload_pending)

    if outcome.partial:
        # The switch said "ok" but took fewer rates than we sent. That is not success: the deck
        # is billed from, and a short deck silently under- or over-charges traffic.
        console.blank()
        console.field("Result", console.red(f"{outcome.partial} file(s) imported fewer rates "
                                            f"than sent"))
        console.line(f"{INDENT}" + console.dim(
            "the deck was kept so the missing rates can be investigated - nothing was archived"))
        return PublishResult(1, deck_id, created, partial=True,
                             reload_pending=reload_pending)

    console.blank()
    console.field("Result", console.green(f"{console.glyphs.ok} done"))
    return PublishResult(0, deck_id, created, reload_pending=reload_pending)


# --------------------------------------------------------------------------- #
# deck                                                                         #
# --------------------------------------------------------------------------- #
def _reuse_or_create(portal, deck_name: str, carrier_name: str, trunk_name: str,
                     ask: "Ask", file_count: int) -> tuple[int, bool, bool] | None:
    """``(deck_id, created, reload_pending)``, or ``None`` when the human aborts."""
    resumed = _resume_interrupted_create(portal, deck_name)
    if resumed is not None:
        return resumed

    existing = portal.find_deck_id(deck_name)
    if existing is not None:
        console.warn(f"deck '{deck_name}' already exists (id {existing})")
        existing_rows = _existing_rate_count(portal, existing)
        if existing_rows:
            console.warn(f"deck {existing} already holds {existing_rows:,} rate(s) - the import "
                         f"inserts, so re-uploading duplicate prefixes will duplicate rows")
        try:
            reuse = _confirm_reuse(ask, deck_name, existing, file_count, existing_rows)
        except MissingInput:
            console.warn(f"deck {existing} already exists and nobody can confirm reuse - aborting")
            return None
        if not reuse:
            return None
        console.field("Deck", console.bold(f"reusing {existing}"))
        return existing, False, False

    operations.record("create_deck", deck_name, status="pending",
                      request={"name": deck_name, "lrn_billing": True})
    response = portal.create_rate_deck(
        deck_name,
        description=carrier_name or trunk_name,
        lrn_billing=True,
    )
    operations.record("create_deck", deck_name, status="done", response=response)
    deck_id = int(response["id"])
    deck_ownership.record(deck_id, name=response.get("name") or deck_name, source="cli")
    store_response(response)
    console.ok(f"created deck {deck_id} {console.dim(console.glyphs.dot)} "
               f"{response.get('name', deck_name)}")
    pending = reload_not_pushed(response)
    if pending:
        warn_reload_pending("deck")
    return deck_id, True, pending


def _resume_interrupted_create(portal, deck_name: str) -> tuple[int, bool, bool] | None:
    """Reuse a deck an earlier, crashed run created, so the retry makes no duplicate.

    Only acts when the intent log has an unmatched ``pending`` create **and** the switch
    really has a deck by that name - i.e. the create committed but the response was never
    saved. In that case the deck is ours, so no reuse prompt is needed.
    """
    if operations.pending("create_deck", deck_name) is None:
        return None
    try:
        existing = portal.find_deck_id(deck_name)
    except (RuntimeError, requests.RequestException):
        return None
    if existing is None:
        return None
    operations.record("create_deck", deck_name, status="done",
                      response={"id": existing, "recovered": True})
    deck_ownership.record(existing, name=deck_name, source="cli_recovered")
    console.ok(f"resumed deck {existing} created by an interrupted run - not creating another")
    return existing, True, False


def _existing_rate_count(portal, deck_id: int) -> int | None:
    """How many rates the existing deck holds, or ``None`` when the portal cannot tell us."""
    getter = getattr(portal, "get_deck", None)
    if not callable(getter):
        return None
    try:
        return int(getter(deck_id).get("rate_count") or 0)
    except (RuntimeError, requests.RequestException, AttributeError, TypeError, ValueError):
        return None


def _confirm_reuse(ask, deck_name: str, existing: int, file_count: int,
                   existing_rows: int | None) -> bool:
    """Ask whether to reuse; a non-empty deck needs an explicit 'reuse anyway'."""
    non_empty = bool(existing_rows)
    question = (f"deck '{deck_name}' exists (id {existing})"
                + (f" with {existing_rows:,} rate(s)" if non_empty else "")
                + " - what now?")
    if callable(getattr(ask, "select", None)):
        options = ["Reuse anyway", "Abort"] if non_empty else ["Reuse it", "Abort"]
        choice = ask_choice(ask, question, options)
        return choice in ("Reuse anyway", "Reuse it", "1")
    hint = "(r)euse anyway / (a)bort" if non_empty else "(r)euse / (a)bort"
    answer = ask(f"reuse deck {existing} for {file_count} file(s)? {hint}")
    return str(answer).strip().lower() in ("r", "reuse", "reuse anyway", "y", "yes")


def reload_not_pushed(response: dict) -> bool:
    """True only when the switch explicitly said it did not push a reload.

    ``reload_pushed`` is how the switch reports whether the change is live. Absent means newer
    or older API than we know - unknown, not a failure - so only an explicit ``False`` counts.
    """
    return response.get("reload_pushed") is False


def warn_reload_pending(what: str) -> None:
    """Say that the change is stored but may not be in effect. Never silently ignore it."""
    console.warn(f"the switch did not push a reload for this {what} - "
                 f"the change may not be live yet")


def remove_orphan(portal, deck_id: int, deck_name: str) -> None:
    """Delete the deck we just created when no file made it onto it."""
    try:
        deck = portal.get_deck(deck_id)
        if int(deck.get("rate_count") or 0) > 0:
            console.warn(f"deck {deck_id} ('{deck_name}') already holds rates - keeping it "
                         f"for inspection instead of deleting evidence")
            return
    except (RuntimeError, requests.RequestException, AttributeError, TypeError, ValueError) as exc:
        # If we cannot prove it is empty, deleting it could destroy imported rates.
        console.warn(f"could not verify deck {deck_id} is empty ({exc}) - leaving it in place")
        return
    try:
        if portal.delete_rate_deck(deck_id):
            deck_ownership.forget(deck_id)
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
def _upload_all(portal, deck_id: int, paths: list[Path]) -> _UploadOutcome:
    """Upload each file, then check the switch took every rate we sent.

    ``errors == 0`` is not proof of a full import: a switch that quietly drops rows reports
    success. The row count we wrote is compared against ``imported`` and any shortfall is
    treated as a failure, because a deck is billed from and a short deck bills wrongly.
    """
    outcome = _UploadOutcome()
    for path in paths:
        expected = _count_rows(path)
        with console.spinner(f"uploading {path.name}"):
            result = portal.upload_rate_deck(deck_id, path)
        if not result.get("ok"):
            outcome.failures += 1
            console.fail(f"FAILED: {result.get('error') or result.get('state') or 'unknown error'}"
                         f" {console.dim(f'({path.name})')}")
            continue
        outcome.landed += 1
        outcome.imported_rows += int(result.get("imported") or 0)
        _verify(path, expected, result, outcome)
    return outcome


def _verify(path: Path, expected: int | None, result: dict,
            outcome: _UploadOutcome) -> None:
    """Report one successful-looking upload, counting any shortfall as a partial import."""
    imported = int(result.get("imported") or 0)
    errors = int(result.get("errors") or 0)
    if errors:
        outcome.partial += 1
        note = " (an errors file is available on the switch)" if result.get("has_errors_file") else ""
        console.warn(f"{path.name} {console.dim(console.glyphs.dot)} "
                     f"{errors:,} rate(s) rejected by the switch{note}")
        return
    if expected is not None and imported != expected:
        outcome.partial += 1
        console.warn(f"{path.name} {console.dim(console.glyphs.dot)} "
                     f"sent {expected:,} rates but the switch imported {imported:,}")
        return
    console.ok(f"{path.name} {console.dim(console.glyphs.dot)} {imported:,} rates")


def _count_rows(path: Path) -> int | None:
    """How many data records the CSV holds, or ``None`` when it cannot be counted.

    Counted from the file we actually wrote rather than from the conversion, so a truncated
    write is caught too. A count that cannot be read must not raise a false mismatch.

    Records, not newlines: a quoted field may legally contain a newline (``"NANPA\\nNORTH"``
    appears in real carrier destination names), which is one record spanning two lines. Counting
    lines would over-count those and fail a perfectly good upload with a false mismatch.
    """
    try:
        # newline="" is required: universal-newline translation would split records before
        # csv.reader ever sees them, reintroducing the very bug this avoids.
        with open(path, encoding="utf-8", newline="") as handle:
            records = sum(1 for row in csv.reader(handle) if row)
    except (OSError, UnicodeDecodeError, csv.Error):
        return None
    # A blank line is not a rate: the cleaner drops fully-blank rows, so the count must too.
    return max(0, records - 1)           # the header is not a rate


def store_response(response: dict, *, trunk_id: int | None = None,
                   trunk_name: str | None = None) -> None:
    """Append the switch's deck-creation response to the audit log, stamped with local time."""
    record = dict(response)
    if trunk_id is not None:
        record.setdefault("trunk_id", int(trunk_id))
    if trunk_name:
        record.setdefault("trunk_name", str(trunk_name))
    record.setdefault("created_at", dt.datetime.now(dt.timezone.utc).strftime(config.UTC_FORMAT))
    try:
        config.append_jsonl(config.DECK_RESPONSES, record)
    except OSError as exc:
        # The deck already exists on the switch; losing the local audit line must not crash
        # the run and leave it half-created.
        console.warn(f"could not record the deck response: {exc}")
