"""Trunk selection: an exact ``--trunk`` match, or a numbered menu a human picks from."""
from __future__ import annotations

from typing import TYPE_CHECKING

from prompting import ask_choice
from ui import console

if TYPE_CHECKING:
    from prompting import Ask


def choose_trunk(portal, wanted: str | None, ask: "Ask") -> tuple[dict, str]:
    """Return ``(trunk, carrier_name)``; raises ValueError when the portal can't answer."""
    with console.spinner("loading trunks"):
        carriers = {c.get("id"): c.get("name", "") for c in portal.list_carriers()}
        trunks = [t for t in portal.list_trunks() if t.get("name")]
    if not trunks:
        raise ValueError("no trunks found on the portal")

    if wanted:
        matches = [t for t in trunks if str(t["name"]).strip().lower() == wanted.strip().lower()]
        if len(matches) == 1:
            trunk = matches[0]
            return trunk, carriers.get(trunk.get("carrier_id"), "")
        if not matches:
            available = ", ".join(str(t["name"]) for t in trunks[:10])
            more = ", ..." if len(trunks) > 10 else ""
            raise ValueError(f"trunk '{wanted}' not found (available: {available}{more})")
        # Same name on more than one carrier: fall through to the menu so a human decides.

    trunk = _pick_from_menu(trunks, carriers, ask)
    return trunk, carriers.get(trunk.get("carrier_id"), "")


def _pick_from_menu(trunks: list[dict], carriers: dict, ask: "Ask") -> dict:
    labels = [f"{carriers.get(t.get('carrier_id'), '')} {console.glyphs.dot} {t['name']}"
              for t in trunks]
    if callable(getattr(ask, "select", None)):
        options = [
            f"{label}  (prefix {trunk['tech_prefix']})" if trunk.get("tech_prefix") else label
            for trunk, label in zip(trunks, labels)
        ]
        chosen = ask_choice(ask, "trunk", options)
        if chosen in options:
            return trunks[options.index(chosen)]
        if chosen.isdigit() and 1 <= int(chosen) <= len(trunks):
            return trunks[int(chosen) - 1]
        raise ValueError(f"invalid trunk selection: {chosen!r}")

    width = max(len(label) for label in labels)

    console.section("Select the trunk to apply the deck to")
    for number, (trunk, label) in enumerate(zip(trunks, labels), start=1):
        prefix = trunk.get("tech_prefix") or ""
        note = f"prefix {prefix}" if prefix else ""
        console.item(number, label, note, width=width)

    choice = str(ask("trunk number")).strip()
    if not choice.isdigit() or not 1 <= int(choice) <= len(trunks):
        raise ValueError(f"invalid trunk selection: {choice!r}")
    return trunks[int(choice) - 1]
