"""Synced switch carriers and trunks stored for the dashboard (DASHBOARD_PLAN §7.12)."""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager

import db


@contextmanager
def _conn(conn: sqlite3.Connection | None):
    owned = conn is None
    active = conn or db.connect()
    try:
        yield active
    finally:
        if owned:
            active.close()


def _active_deck_billing_cycle(portal, deck_id) -> str | None:
    """The switch deck's ``billing_cycle`` (e.g. ``12/6``), or None when unavailable."""
    if deck_id is None:
        return None
    getter = getattr(portal, "get_deck", None)
    if not callable(getter):
        return None
    try:
        deck = getter(deck_id)
    except Exception:  # noqa: BLE001 - a hint must never fail trunk sync
        return None
    value = str((deck or {}).get("billing_cycle") or "").strip()
    return value or None


def sync_trunks(portal, *, conn: sqlite3.Connection | None = None,
                now: str | None = None) -> dict:
    """Copy the switch's carriers and trunks into ``carriers``/``trunks``.

    Also records the active deck's billing cycle per trunk (``default_billing_cycle``) so the
    upload form can prefill it without the web process calling the portal.
    """
    stamp = now or db.now_utc()
    carriers = portal.list_carriers()
    trunks = portal.list_trunks()
    with _conn(conn) as active, active:
        mappings: dict[str, int] = {}
        for carrier in carriers:
            switch_id = carrier.get("id")
            if switch_id is None:
                continue
            key = str(switch_id)
            name = str(carrier.get("name") or key)
            row = active.execute(
                "SELECT id FROM carriers WHERE switch_carrier_id=?", (key,)).fetchone()
            if row:
                local_id = int(row[0])
                active.execute("UPDATE carriers SET name=? WHERE id=?", (name, local_id))
            else:
                cur = active.execute(
                    "INSERT INTO carriers (switch_carrier_id, name) VALUES (?, ?)",
                    (key, name),
                )
                local_id = int(cur.lastrowid)
            mappings[key] = local_id

        for trunk in trunks:
            trunk_id = trunk.get("id")
            if trunk_id is None or not trunk.get("name"):
                continue
            carrier_key = trunk.get("carrier_id")
            carrier_id = mappings.get(str(carrier_key)) if carrier_key is not None else None
            active_deck_id = trunk.get("rate_deck_id")
            billing_cycle = _active_deck_billing_cycle(portal, active_deck_id)
            if billing_cycle is None:
                existing = active.execute(
                    "SELECT default_billing_cycle FROM trunks WHERE id=?",
                    (int(trunk_id),)).fetchone()
                billing_cycle = existing[0] if existing else None
            active.execute(
                "INSERT INTO trunks"
                " (id, carrier_id, name, active_deck_id, default_billing_cycle, synced_at)"
                " VALUES (?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(id) DO UPDATE SET"
                "   carrier_id=excluded.carrier_id, name=excluded.name,"
                "   active_deck_id=excluded.active_deck_id,"
                "   default_billing_cycle=excluded.default_billing_cycle,"
                "   synced_at=excluded.synced_at",
                (int(trunk_id), carrier_id, str(trunk["name"]),
                 active_deck_id, billing_cycle, stamp),
            )
    return {"carriers": len(carriers), "trunks": len(trunks), "synced_at": stamp}


def list_carriers(*, conn: sqlite3.Connection | None = None) -> list[dict]:
    with _conn(conn) as active:
        rows = active.execute("SELECT * FROM carriers ORDER BY name, id").fetchall()
        return [dict(row) for row in rows]


def list_trunks(*, conn: sqlite3.Connection | None = None) -> list[dict]:
    with _conn(conn) as active:
        rows = active.execute(
            "SELECT t.*, c.name AS carrier_name FROM trunks t"
            " LEFT JOIN carriers c ON c.id = t.carrier_id"
            " ORDER BY t.name, t.id").fetchall()
        return [dict(row) for row in rows]


def get_trunk(trunk_id: int, *, conn: sqlite3.Connection | None = None) -> dict | None:
    with _conn(conn) as active:
        row = active.execute(
            "SELECT t.*, c.name AS carrier_name FROM trunks t"
            " LEFT JOIN carriers c ON c.id = t.carrier_id"
            " WHERE t.id=?", (trunk_id,)).fetchone()
        return dict(row) if row else None
