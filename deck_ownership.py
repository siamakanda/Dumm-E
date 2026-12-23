"""Durable ledger of switch rate decks created by Dumm-E (shared SQLite DB).

Rollback, Discard and retention deletion rely on knowing that Dumm-E created a deck. The DB table
is authoritative and survives JSONL log rotation; ``operations.owns_deck`` remains a read fallback
for decks created before the ledger existed.
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

import config
import db
import operations


@contextmanager
def _conn(conn):
    owned = conn is None
    active = conn or db.connect()
    try:
        yield active
    finally:
        if owned:
            active.close()


def record(deck_id, *, name=None, job_id=None, source=None, conn=None) -> bool:
    """Remember that Dumm-E created ``deck_id``; never raises."""
    try:
        target = int(deck_id)
    except (TypeError, ValueError):
        return False
    try:
        with _conn(conn) as active, active:
            active.execute(
                "INSERT INTO owned_decks (deck_id, name, job_id, source, created_at)"
                " VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT(deck_id) DO UPDATE SET"
                "  name=COALESCE(excluded.name, owned_decks.name),"
                "  job_id=COALESCE(excluded.job_id, owned_decks.job_id),"
                "  source=COALESCE(excluded.source, owned_decks.source)",
                (target, str(name) if name else None, job_id, source, db.now_utc()))
        return True
    except (sqlite3.Error, OSError, TypeError, ValueError):
        return False


def is_owned(deck_id) -> bool:
    """True when the DB ledger records this deck, falling back to the operations log."""
    try:
        target = int(deck_id)
    except (TypeError, ValueError):
        return False
    try:
        with _conn(None) as active:
            row = active.execute(
                "SELECT 1 FROM owned_decks WHERE deck_id=?", (target,)).fetchone()
        if row is not None:
            return True
    except Exception:  # noqa: BLE001 - fall back to the append-only intent log
        pass
    if operations.owns_deck(target):
        record(target, source="operations_backfill")
        return True
    return False


def forget(deck_id, *, conn=None) -> bool:
    """Remove a deck from the ledger after it was deleted from the switch."""
    try:
        target = int(deck_id)
    except (TypeError, ValueError):
        return False
    try:
        with _conn(conn) as active, active:
            cur = active.execute("DELETE FROM owned_decks WHERE deck_id=?", (target,))
            return cur.rowcount == 1
    except (sqlite3.Error, OSError):
        return False


def list_owned(*, conn=None) -> list[dict]:
    try:
        with _conn(conn) as active:
            rows = active.execute(
                "SELECT * FROM owned_decks ORDER BY deck_id").fetchall()
            return [dict(row) for row in rows]
    except (sqlite3.Error, OSError):
        return []


def name_for(deck_id, *, conn=None) -> str | None:
    """Recorded name for a deck in the ownership ledger, or ``None``."""
    try:
        target = int(deck_id)
    except (TypeError, ValueError):
        return None
    try:
        with _conn(conn) as active:
            row = active.execute(
                "SELECT name FROM owned_decks WHERE deck_id=?", (target,)).fetchone()
        return str(row[0]) if row and row[0] else None
    except (sqlite3.Error, OSError):
        return None


def backfill_from_operations(*, conn=None) -> int:
    """Seed the DB ledger from existing done create-deck intent records; returns new rows."""
    path = Path(config.OPERATIONS_LOG)
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return 0
    existing = {row.get("deck_id") for row in list_owned(conn=conn)}
    added = 0
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if entry.get("kind") != "create_deck" or entry.get("status") != "done":
            continue
        response = entry.get("response")
        if not isinstance(response, dict):
            continue
        try:
            deck_id = int(response.get("id"))
        except (TypeError, ValueError):
            continue
        if deck_id in existing:
            continue
        if record(deck_id, name=entry.get("key"), source="operations_backfill",
                  conn=conn):
            existing.add(deck_id)
            added += 1
    return added
