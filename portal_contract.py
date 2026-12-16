"""Read-only portal API contract probe.

Checks only GET-style metadata/deck reads by default; rows fetches use the portal's normal
read path (export-first with fallback) and never alter a deck or trunk.
"""
from __future__ import annotations


def _check(checks: list[dict], name: str, fn, *, required: bool = True):
    try:
        result = fn()
    except Exception as exc:  # noqa: BLE001 - contract probe reports every failure
        checks.append({"name": name, "ok": False, "required": required,
                       "detail": str(exc)})
        return None
    detail = result if isinstance(result, str) else "ok"
    checks.append({"name": name, "ok": True, "required": required, "detail": detail})
    return result


def probe(portal, *, trunk_name: str | None = None,
          include_export: bool = False) -> dict:
    checks: list[dict] = []
    carriers = _check(checks, "list_carriers",
                      lambda: _validate_list(portal.list_carriers(), "carriers"))
    trunks = _check(checks, "list_trunks", portal.list_trunks)
    if trunks is None:
        return {"ok": False, "checks": checks, "trunk_id": None, "deck_id": None}
    if not isinstance(trunks, list) or not trunks:
        checks.append({"name": "trunks_nonempty", "ok": False, "required": True,
                       "detail": "no trunks returned"})
        return {"ok": False, "checks": checks, "trunk_id": None, "deck_id": None}
    checks.append({"name": "trunks_nonempty", "ok": True, "required": True,
                   "detail": f"{len(trunks)} trunk(s)"})

    wanted = str(trunk_name or "").strip().lower()
    chosen = None
    if wanted:
        for trunk in trunks:
            if str(trunk.get("name") or "").strip().lower() == wanted:
                chosen = trunk
                break
        if chosen is None:
            for trunk in trunks:
                if wanted in str(trunk.get("name") or "").strip().lower():
                    chosen = trunk
                    break
    else:
        chosen = trunks[0]
    if chosen is None or chosen.get("id") is None:
        checks.append({"name": "select_trunk", "ok": False, "required": True,
                       "detail": f"trunk '{trunk_name}' not found"})
        return {"ok": False, "checks": checks, "trunk_id": None, "deck_id": None}
    trunk_id = int(chosen["id"])
    checks.append({"name": "select_trunk", "ok": True, "required": True,
                   "detail": f"#{trunk_id} {chosen.get('name') or ''}"})

    live_trunk = _check(checks, "get_trunk", lambda: portal.get_trunk(trunk_id))
    deck_id = None
    if isinstance(live_trunk, dict):
        deck_id = live_trunk.get("rate_deck_id")
    if deck_id is None:
        getter = getattr(portal, "get_trunk_active_deck_id", None)
        if callable(getter):
            deck_id = _check(checks, "get_trunk_active_deck_id",
                             lambda: getter(trunk_id))
    if deck_id is None:
        checks.append({"name": "active_deck", "ok": True, "required": False,
                       "detail": "no active deck assigned; deck checks skipped"})
        return {"ok": all(c["ok"] or not c.get("required") for c in checks),
                "checks": checks, "trunk_id": trunk_id, "deck_id": None}
    deck_id = int(deck_id)
    checks.append({"name": "active_deck", "ok": True, "required": False,
                   "detail": f"deck #{deck_id}"})

    deck = _check(checks, "get_deck", lambda: portal.get_deck(deck_id))
    if isinstance(deck, dict):
        checks.append({"name": "deck_shape", "ok": "id" in deck or "name" in deck,
                       "required": True,
                       "detail": f"name={deck.get('name')!r} id={deck.get('id')}"})
    if hasattr(portal, "get_deck_row_count"):
        _check(checks, "get_deck_row_count",
               lambda: _nonnegative_int(portal.get_deck_row_count(deck_id)))
    if include_export:
        rows = _check(checks, "get_deck_rows", lambda: portal.get_deck_rows(deck_id))
        if rows is not None:
            shape_ok = isinstance(rows, list) and (
                not rows or ("prefix" in rows[0] and "inter_rate" in rows[0]))
            checks.append({"name": "rows_shape", "ok": shape_ok, "required": True,
                           "detail": f"{len(rows) if isinstance(rows, list) else 0} row(s)"})
    return {"ok": all(c["ok"] or not c.get("required") for c in checks),
            "checks": checks, "trunk_id": trunk_id, "deck_id": deck_id,
            "carriers": len(carriers) if isinstance(carriers, list) else None}


def _validate_list(items, label: str) -> str:
    if not isinstance(items, list) or any(not isinstance(x, dict) for x in items):
        raise ValueError(f"{label} response is not a list of objects")
    return f"{len(items)} {label}"


def _nonnegative_int(value) -> str:
    number = int(value)
    if number < 0:
        raise ValueError(f"negative count: {value}")
    return f"{number} row(s)"
