"""Read-only portal API contract probe.

Checks only GET-style metadata/deck reads by default; rows fetches use the portal's normal
read path (export-first with fallback) and never alter a deck or trunk. Each check carries a
failure ``kind`` (endpoint moved, auth, schema, HTML login, unreachable, rate limited...) so the
health monitor can classify an API change instead of reporting one flat "failed".
"""
from __future__ import annotations

from portal import classify_exception, kind_label


def _kind_of(exc: BaseException) -> str:
    kind = getattr(exc, "kind", None)
    if kind:
        return str(kind)
    if isinstance(exc, ValueError):
        return "schema"
    return classify_exception(exc)


def _failure(checks: list[dict], name: str, exc: BaseException, *, required: bool,
             method: str | None = None, endpoint: str | None = None) -> None:
    kind = _kind_of(exc)
    status = getattr(exc, "status", None)
    if status is None:
        status = getattr(exc, "status_code", None)
    checks.append({
        "name": name, "ok": False, "required": required, "detail": str(exc),
        "kind": kind, "kind_label": kind_label(kind), "status": status,
        "method": getattr(exc, "method", None) or method,
        "endpoint": getattr(exc, "path", None) or endpoint,
    })


def _check(checks: list[dict], name: str, fn, *, required: bool = True,
           method: str | None = None, endpoint: str | None = None):
    try:
        result = fn()
    except Exception as exc:  # noqa: BLE001 - contract probe reports every failure
        _failure(checks, name, exc, required=required, method=method, endpoint=endpoint)
        return None
    detail = result if isinstance(result, str) else "ok"
    checks.append({
        "name": name, "ok": True, "required": required, "detail": detail,
        "kind": None, "kind_label": "", "status": None,
        "method": method, "endpoint": endpoint,
    })
    return result


def _shape_check(checks: list[dict], name: str, fn, *, required: bool = True,
                 method: str | None = None, endpoint: str | None = None) -> None:
    try:
        detail = fn()
    except Exception as exc:  # noqa: BLE001 - a bad shape is a reported check, not a crash
        _failure(checks, name, exc, required=required, method=method, endpoint=endpoint)
        return
    checks.append({
        "name": name, "ok": True, "required": required, "detail": detail,
        "kind": None, "kind_label": "", "status": None,
        "method": method, "endpoint": endpoint,
    })


def probe(portal, *, trunk_name: str | None = None,
          include_export: bool = False) -> dict:
    checks: list[dict] = []
    carriers = _check(checks, "list_carriers",
                      lambda: _validate_list(portal.list_carriers(), "carriers"),
                      method="GET", endpoint="carriers")
    _check(checks, "list_decks",
           lambda: _validate_list(portal.list_decks(), "rate decks"),
           method="GET", endpoint="rate-decks")
    trunks = _check(checks, "list_trunks", portal.list_trunks,
                    method="GET", endpoint="carrier-trunks")
    if trunks is None:
        return {"ok": False, "checks": checks, "trunk_id": None, "deck_id": None}
    if not isinstance(trunks, list) or not trunks:
        _shape_check(checks, "trunks_nonempty",
                     lambda: _raise("no trunks returned"),
                     required=True, method="GET", endpoint="carrier-trunks")
        return {"ok": False, "checks": checks, "trunk_id": None, "deck_id": None}
    checks.append({
        "name": "trunks_nonempty", "ok": True, "required": True,
        "detail": f"{len(trunks)} trunk(s)", "kind": None, "kind_label": "",
        "status": None, "method": "GET", "endpoint": "carrier-trunks",
    })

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
        _shape_check(
            checks, "select_trunk",
            lambda: _raise(f"trunk '{trunk_name}' not found"),
            required=True, method="GET", endpoint="carrier-trunks")
        return {"ok": False, "checks": checks, "trunk_id": None, "deck_id": None}
    trunk_id = int(chosen["id"])
    checks.append({
        "name": "select_trunk", "ok": True, "required": True,
        "detail": f"#{trunk_id} {chosen.get('name') or ''}", "kind": None,
        "kind_label": "", "status": None, "method": "GET",
        "endpoint": "carrier-trunks",
    })

    live_trunk = _check(checks, "get_trunk", lambda: portal.get_trunk(trunk_id),
                        method="GET", endpoint=f"carrier-trunks/{trunk_id}")
    deck_id = None
    if isinstance(live_trunk, dict):
        deck_id = live_trunk.get("rate_deck_id")
    if deck_id is None:
        getter = getattr(portal, "get_trunk_active_deck_id", None)
        if callable(getter):
            deck_id = _check(checks, "get_trunk_active_deck_id",
                             lambda: getter(trunk_id),
                             method="GET", endpoint=f"carrier-trunks/{trunk_id}")
    if deck_id is None:
        checks.append({
            "name": "active_deck", "ok": True, "required": False,
            "detail": "no active deck assigned; deck checks skipped",
            "kind": None, "kind_label": "", "status": None,
            "method": "GET", "endpoint": f"carrier-trunks/{trunk_id}",
        })
        return {"ok": all(c["ok"] or not c.get("required") for c in checks),
                "checks": checks, "trunk_id": trunk_id, "deck_id": None}
    deck_id = int(deck_id)
    checks.append({
        "name": "active_deck", "ok": True, "required": False,
        "detail": f"deck #{deck_id}", "kind": None, "kind_label": "",
        "status": None, "method": "GET", "endpoint": f"carrier-trunks/{trunk_id}",
    })

    deck_endpoint = f"rate-decks/{deck_id}"
    deck = _check(checks, "get_deck", lambda: portal.get_deck(deck_id),
                  method="GET", endpoint=deck_endpoint)
    if isinstance(deck, dict):
        _shape_check(checks, "deck_shape", lambda: _validate_deck(deck),
                     required=True, method="GET", endpoint=deck_endpoint)
    else:
        _shape_check(checks, "deck_shape",
                     lambda: _raise("get_deck returned no deck object"),
                     required=True, method="GET", endpoint=deck_endpoint)
    if hasattr(portal, "get_deck_row_count"):
        _check(checks, "get_deck_row_count",
               lambda: _nonnegative_int(portal.get_deck_row_count(deck_id)),
               method="GET", endpoint=deck_endpoint)
    probe_rates = getattr(portal, "probe_rates", None)
    if callable(probe_rates):
        _check(checks, "rates_sample", lambda: probe_rates(deck_id),
               method="GET", endpoint=f"rate-decks/{deck_id}/rates")
    if include_export:
        rows = _check(checks, "get_deck_rows", lambda: portal.get_deck_rows(deck_id),
                      method="POST", endpoint=f"rate-decks/{deck_id}/rates/export")
        if rows is not None:
            _shape_check(checks, "rows_shape", lambda: _validate_rows(rows),
                         required=True, method="POST",
                         endpoint=f"rate-decks/{deck_id}/rates/export")
    return {"ok": all(c["ok"] or not c.get("required") for c in checks),
            "checks": checks, "trunk_id": trunk_id, "deck_id": deck_id,
            "carriers": len(carriers) if isinstance(carriers, list) else None}


def _raise(message: str):
    raise ValueError(message)


def _validate_list(items, label: str) -> str:
    if not isinstance(items, list) or any(not isinstance(x, dict) for x in items):
        raise ValueError(f"{label} response is not a list of objects")
    return f"{len(items)} {label}"


def _validate_deck(deck) -> str:
    missing = [name for name in ("id", "name", "rate_count", "enabled") if name not in deck]
    if missing:
        raise ValueError(f"deck response is missing: {', '.join(missing)}")
    if not isinstance(deck.get("enabled"), bool):
        raise ValueError("deck field 'enabled' is not a boolean")
    if isinstance(deck.get("rate_count"), bool) or not isinstance(deck.get("rate_count"), int):
        raise ValueError("deck field 'rate_count' is not an integer")
    return f"name={deck.get('name')!r} id={deck.get('id')}"


def _validate_rows(rows) -> str:
    if not isinstance(rows, list):
        raise ValueError("rows response is not a list")
    for row in rows:
        if not isinstance(row, dict) or not {"prefix", "inter_rate", "intra_rate"} <= set(row):
            raise ValueError("rate row shape differs (need prefix, inter_rate, intra_rate)")
    return f"{len(rows)} row(s)"


def _nonnegative_int(value) -> str:
    number = int(value)
    if number < 0:
        raise ValueError(f"negative count: {value}")
    return f"{number} row(s)"
