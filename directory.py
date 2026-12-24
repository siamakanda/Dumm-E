"""Synced switch carriers and trunks stored for the dashboard (DASHBOARD_PLAN §7.12)."""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager

import config
import db
from domain import parse_billing_cycle


@contextmanager
def _conn(conn: sqlite3.Connection | None):
    owned = conn is None
    active = conn or db.connect()
    try:
        yield active
    finally:
        if owned:
            active.close()


def _normalise_cycle(value) -> str | None:
    try:
        init, increment = parse_billing_cycle(value)
    except (TypeError, ValueError):
        return None
    return f"{init}/{increment}"


def _active_deck_billing_cycle(portal, deck_id) -> str | None:
    """The switch deck's ``billing_cycle`` (e.g. ``12/6``), or None when unavailable."""
    if deck_id is None or portal is None:
        return None
    getter = getattr(portal, "get_deck", None)
    if not callable(getter):
        return None
    try:
        deck = getter(deck_id)
    except Exception:  # noqa: BLE001 - a hint must never fail trunk sync
        return None
    return _normalise_cycle((deck or {}).get("billing_cycle"))


def _job_billing_cycle(active: sqlite3.Connection, deck_id) -> str | None:
    """Confirmed cycle recorded by Dumm-E for the job that used this deck."""
    if deck_id is None:
        return None
    queries = (
        "SELECT j.billing_cycle FROM owned_decks o JOIN jobs j ON j.id = o.job_id"
        " WHERE o.deck_id=? AND o.job_id IS NOT NULL AND j.billing_cycle_confirmed=1"
        " ORDER BY j.id DESC LIMIT 1",
        "SELECT billing_cycle FROM jobs WHERE switch_deck_id=?"
        " AND billing_cycle_confirmed=1 ORDER BY id DESC LIMIT 1",
    )
    for query in queries:
        try:
            row = active.execute(query, (int(deck_id),)).fetchone()
        except (sqlite3.Error, TypeError, ValueError):
            row = None
        if row:
            cycle = _normalise_cycle(row[0])
            if cycle:
                return cycle
    return None


def _latest_trunk_job_cycle(active: sqlite3.Connection, trunk_id) -> str | None:
    if trunk_id is None:
        return None
    try:
        rows = active.execute(
            "SELECT billing_cycle FROM jobs WHERE trunk_id=?"
            " AND billing_cycle_confirmed=1 ORDER BY id DESC LIMIT 20",
            (int(trunk_id),)).fetchall()
    except (sqlite3.Error, TypeError, ValueError):
        return None
    for row in rows:
        cycle = _normalise_cycle(row[0])
        if cycle:
            return cycle
    return None


def _deck_is_owned(active: sqlite3.Connection, deck_id) -> bool:
    if deck_id is None:
        return False
    try:
        row = active.execute(
            "SELECT 1 FROM owned_decks WHERE deck_id=?", (int(deck_id),)).fetchone()
    except (sqlite3.Error, TypeError, ValueError):
        return False
    return row is not None


def _resolve_cycle(active: sqlite3.Connection, portal, trunk_id, deck_id, *,
                   existing_cycle=None, existing_source=None) -> tuple[str, str]:
    """Pick the smartest valid cycle: active job > Dumm-E deck history > portal > carried."""
    job_cycle = _job_billing_cycle(active, deck_id)
    if job_cycle:
        return job_cycle, "job"
    owned = _deck_is_owned(active, deck_id)
    if owned:
        # Decks created by Dumm-E may carry the portal default (6/6) rather than the real
        # job cycle, so prefer the trunk's latest confirmed job before asking the portal.
        trunk_cycle = _latest_trunk_job_cycle(active, trunk_id)
        if trunk_cycle:
            return trunk_cycle, "job_history"
    portal_cycle = _active_deck_billing_cycle(portal, deck_id)
    if portal_cycle:
        return portal_cycle, "portal"
    if not owned:
        trunk_cycle = _latest_trunk_job_cycle(active, trunk_id)
        if trunk_cycle:
            return trunk_cycle, "job_history"
    carried = _normalise_cycle(existing_cycle)
    if carried:
        return carried, str(existing_source or "carried")
    default_cycle = _normalise_cycle(config.DEFAULT_BILLING_CYCLE) or "12/6"
    return default_cycle, "default"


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
            existing = active.execute(
                "SELECT default_billing_cycle, default_billing_cycle_source"
                " FROM trunks WHERE id=?", (int(trunk_id),)).fetchone()
            billing_cycle, cycle_source = _resolve_cycle(
                active, portal, int(trunk_id), active_deck_id,
                existing_cycle=existing[0] if existing else None,
                existing_source=existing[1] if existing else None)
            active.execute(
                "INSERT INTO trunks"
                " (id, carrier_id, name, active_deck_id, default_billing_cycle,"
                "  default_billing_cycle_source, synced_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(id) DO UPDATE SET"
                "   carrier_id=excluded.carrier_id, name=excluded.name,"
                "   active_deck_id=excluded.active_deck_id,"
                "   default_billing_cycle=excluded.default_billing_cycle,"
                "   default_billing_cycle_source=excluded.default_billing_cycle_source,"
                "   synced_at=excluded.synced_at",
                (int(trunk_id), carrier_id, str(trunk["name"]),
                 active_deck_id, billing_cycle, cycle_source, stamp),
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


def record_active_deck(trunk_id: int, deck_id, *, portal=None,
                       conn: sqlite3.Connection | None = None,
                       now: str | None = None) -> dict | None:
    """Update a trunk's cached active deck and cycle after a Dumm-E trunk change."""
    stamp = now or db.now_utc()
    with _conn(conn) as active, active:
        row = active.execute(
            "SELECT default_billing_cycle, default_billing_cycle_source"
            " FROM trunks WHERE id=?", (int(trunk_id),)).fetchone()
        if row is None:
            return None
        if deck_id is None:
            cycle = row[0]
            source = row[1]
        else:
            cycle, source = _resolve_cycle(
                active, portal, int(trunk_id), deck_id,
                existing_cycle=row[0], existing_source=row[1])
        active.execute(
            "UPDATE trunks SET active_deck_id=?, default_billing_cycle=?,"
            " default_billing_cycle_source=?, synced_at=? WHERE id=?",
            (int(deck_id) if deck_id is not None else None, cycle, source,
             stamp, int(trunk_id)))
    return {"trunk_id": int(trunk_id), "active_deck_id": deck_id,
            "default_billing_cycle": cycle, "default_billing_cycle_source": source}


def repair_trunk_billing_cycles(*, conn: sqlite3.Connection | None = None) -> dict:
    """Repair legacy 6/6 portal defaults using confirmed Dumm-E job history."""
    updated: list[int] = []
    with _conn(conn) as active, active:
        rows = active.execute(
            "SELECT id, active_deck_id, default_billing_cycle,"
            " default_billing_cycle_source FROM trunks ORDER BY id").fetchall()
        for row in rows:
            trunk_id = int(row[0])
            deck_id = row[1]
            if deck_id is None:
                continue
            cycle, source = _resolve_cycle(
                active, None, trunk_id, deck_id,
                existing_cycle=row[2], existing_source=row[3])
            if source == "job" or (source == "job_history"
                                   and _deck_is_owned(active, deck_id)):
                if row[2] != cycle or row[3] != source:
                    active.execute(
                        "UPDATE trunks SET default_billing_cycle=?,"
                        " default_billing_cycle_source=? WHERE id=?",
                        (cycle, source, trunk_id))
                    updated.append(trunk_id)
    return {"updated": len(updated), "trunk_ids": updated}
