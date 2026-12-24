"""Trunk selection: an exact ``--trunk`` match, or a picker a human chooses from."""
from __future__ import annotations

from typing import TYPE_CHECKING

import state
from domain import Cancelled
from prompting import ask_choice, ask_prefilled
from ui import console

if TYPE_CHECKING:
    from prompting import Ask


def choose_trunk(portal, wanted: str | None, ask: "Ask") -> tuple[dict, str]:
    """Return ``(trunk, carrier_name)``; raises ValueError when the portal can't answer."""
    with console.spinner("loading trunks"):
        carriers = {c.get("id"): c.get("name", "") for c in portal.list_carriers()}
        trunks = [t for t in portal.list_trunks() if t.get("name")]
        decks = _deck_names(portal)
    if not trunks:
        raise ValueError("no trunks found on the portal")

    if wanted:
        matches = [t for t in trunks if str(t["name"]).strip().lower() == wanted.strip().lower()]
        if len(matches) == 1:
            trunk = matches[0]
            _remember(trunk)
            return trunk, carriers.get(trunk.get("carrier_id"), "")
        if not matches:
            available = ", ".join(str(t["name"]) for t in trunks[:10])
            more = ", ..." if len(trunks) > 10 else ""
            raise ValueError(f"trunk '{wanted}' not found (available: {available}{more})")
        # Same name on more than one carrier: fall through to the menu so a human decides.

    trunk = _pick_from_menu(trunks, carriers, decks, ask)
    _remember(trunk)
    return trunk, carriers.get(trunk.get("carrier_id"), "")


def _deck_names(portal) -> dict:
    """``deck_id -> name`` when the portal can list decks, else an empty map."""
    lister = getattr(portal, "list_decks", None)
    if not callable(lister):
        return {}
    try:
        return {d["deck_id"]: d["name"] for d in lister()}
    except Exception:  # noqa: BLE001 - the deck column is a nicety, not required
        return {}


def _remember(trunk: dict) -> None:
    try:
        state.set_value("last_trunk", str(trunk.get("name", "")))
    except Exception:  # noqa: BLE001 - remembering a choice must never break a run
        pass


def _describe(trunk: dict, carriers: dict, decks: dict) -> tuple[str, str]:
    """``(label, note)``: carrier · name, and prefix / current deck.

    Deliberately *not* clipped here. The selector clips to the terminal width itself, so a fixed
    cut at 34 characters only hid the part that tells two similar trunks apart. The trunk name is
    what identifies the row, so it gets the space and the deck note gives way.
    """
    carrier = carriers.get(trunk.get("carrier_id"), "")
    label = f"{carrier} {console.glyphs.dot} {trunk['name']}" if carrier else str(trunk["name"])
    current = trunk.get("rate_deck_id")
    if current and decks.get(current):
        deck = f"{decks[current]} #{current}"
    elif current:
        deck = f"#{current}"
    else:
        deck = "no deck"
    prefix = f"prefix {trunk['tech_prefix']}" if trunk.get("tech_prefix") else ""
    note = f"{prefix} {console.glyphs.dot} {deck}" if prefix else deck
    return label, note


def _pick_from_menu(trunks: list[dict], carriers: dict, decks: dict, ask: "Ask") -> dict:
    last = state.get("last_trunk")
    labels, notes = zip(*(_describe(t, carriers, decks) for t in trunks), strict=True)
    labels = [f"{label} *" if label.endswith(f"{t['name']}") and last == t["name"] else label
              for label, t in zip(labels, trunks, strict=True)]

    if callable(getattr(ask, "select", None)):
        if len(trunks) > 15:
            # Show what we found *before* asking to filter, or the prompt looks like a dead end.
            _show_count(len(trunks), last)
            query = _filter_query(ask)
            if query:
                kept = [(t, label, note) for t, label, note in zip(trunks, labels, notes, strict=True)
                        if query in str(t["name"]).lower()
                        or query in str(carriers.get(t.get("carrier_id"), "")).lower()]
                if kept:
                    trunks, labels, notes = (list(col) for col in zip(*kept, strict=True))
                    if len(trunks) == 1:
                        return trunks[0]
                else:
                    console.warn(f"no trunk matches '{query}' - showing all")
        options = [f"{label}  ({note})" for label, note in zip(labels, notes, strict=True)]
        # No box and numbered rows: a border costs four columns, and these names need the room.
        chosen = ask_choice(ask, "pick a trunk", options, numbered=True, boxed=False)
        if chosen in options:
            return trunks[options.index(chosen)]
        if chosen.isdigit() and 1 <= int(chosen) <= len(trunks):
            return trunks[int(chosen) - 1]
        raise ValueError(f"invalid trunk selection: {chosen!r}")

    width = max(len(label) for label in labels)

    console.section("Select the trunk")
    for number, (label, note) in enumerate(zip(labels, notes, strict=True), start=1):
        console.item(number, label, note, width=width)

    choice = str(ask("pick a number")).strip()
    if not choice.isdigit() or not 1 <= int(choice) <= len(trunks):
        raise ValueError(f"invalid trunk selection: {choice!r}")
    return trunks[int(choice) - 1]


def _filter_query(ask) -> str:
    """Read a filter term, or an empty string to show everything.

    Filtering is optional, so backing out must not cancel the run. A blank answer, ESC or any
    error from the prompt all mean "no filter" rather than aborting.
    """
    try:
        return str(ask_prefilled(ask, "filter trunks", "")).strip().lower()
    except Cancelled:
        return ""


def _show_count(total: int, last: str | None) -> None:
    """Say how many trunks the portal returned, so a filter prompt has context."""
    console.section("Trunks")
    console.field("Found", f"{total} trunk(s)")
    if last:
        console.field("Last used", console.bold(str(last)), "marked * below")
