"""Learned mappings (DASHBOARD_PLAN D6): carrier-scoped header profiles, global column aliases
and scoped trunk aliases.

A header profile stays scoped to a carrier (its transforms such as ``rate_scale`` and
``strip_currency`` are carrier-specific); learned column-name aliases are global across all
trunks and carriers (``global_column_alias``). Trunk aliases still need a carrier or sender domain
(never global; enforced by the schema CHECK and ``save_alias``).
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import contextmanager

import db

MAPPING_TARGETS = ("prefix", "inter_rate", "intra_rate", "indeterminate_rate",
                   "connect_fee", "init_duration", "increment", "grace_time",
                   "effective_date")
REQUIRED_TARGETS = ("prefix", "inter_rate", "intra_rate")


@contextmanager
def _conn(conn: sqlite3.Connection | None):
    owned = conn is None
    active = conn or db.connect()
    try:
        yield active
    finally:
        if owned:
            active.close()


def normalize_header(value) -> str:
    return " ".join(str(value or "").replace("\ufeff", "").replace("_", " ").strip().lower().split())


def header_fingerprint(headers) -> str:
    """SHA-256 of the normalized, lowercased header list joined with ``|``."""
    joined = "|".join(normalize_header(header) for header in headers)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


def normalize_alias(value) -> str:
    return " ".join(str(value or "").strip().lower().split())


def get_active_profile(carrier_id: int | None, headers, *,
                       conn: sqlite3.Connection | None = None) -> dict | None:
    if carrier_id is None:
        return None
    fingerprint = header_fingerprint(headers)
    with _conn(conn) as active:
        row = active.execute(
            "SELECT * FROM header_profile WHERE carrier_id=? AND fingerprint=? AND active=1"
            " ORDER BY id DESC LIMIT 1", (int(carrier_id), fingerprint)).fetchone()
    return _profile_row(row) if row else None


def get_global_profile(headers, *,
                       conn: sqlite3.Connection | None = None) -> dict | None:
    """Any active carrier profile with this exact header layout, usable by every carrier.

    Only the column mapping is reused globally; the caller must ignore the profile's transforms
    (``rate_scale``/``strip_currency`` stay scoped to the carrier that confirmed them).
    """
    fingerprint = header_fingerprint(headers)
    with _conn(conn) as active:
        row = active.execute(
            "SELECT * FROM header_profile WHERE fingerprint=? AND active=1"
            " ORDER BY id DESC LIMIT 1", (fingerprint,)).fetchone()
    return _profile_row(row) if row else None


def save_global_aliases(column_map: dict, *, confirmed_by: str,
                        source_job_id: int | None = None,
                        source_carrier_id: int | None = None,
                        conn: sqlite3.Connection | None = None) -> list[int]:
    """Remember column-name aliases globally for all trunks/carriers (one active per header).

    Transforms are deliberately not stored here: a rate scale or currency strip confirmed for
    one carrier must never be applied automatically to another carrier's deck.
    """
    stamp = db.now_utc()
    saved: list[int] = []
    seen: set[str] = set()
    with _conn(conn) as active, active:
        for target in MAPPING_TARGETS:
            source = column_map.get(target)
            if source is None or not str(source).strip():
                continue
            normalized = normalize_header(source)
            if not normalized or normalized in seen:
                continue
            seen.add(normalized)
            active.execute(
                "UPDATE global_column_alias SET active=0 WHERE source_norm=? AND active=1",
                (normalized,))
            cur = active.execute(
                "INSERT INTO global_column_alias"
                " (source_norm, source_header, target, confirmed_by, confirmed_at,"
                "  source_job_id, source_carrier_id, active)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, 1)",
                (normalized, str(source).strip(), target, confirmed_by, stamp,
                 source_job_id, source_carrier_id))
            saved.append(int(cur.lastrowid))
    return saved


def remember_mapping(*, carrier_id: int | None, headers, column_map: dict,
                     transforms: dict | None = None, confirmed_by: str,
                     source_job_id: int | None = None,
                     conn: sqlite3.Connection | None = None) -> dict:
    """Save a confirmed mapping: global column aliases plus a carrier profile when possible.

    A trunk without a carrier still learns global column aliases; its transforms stay on the job
    (and a carrier profile, when one exists, keeps them carrier-scoped).
    """
    profile_id = None
    if carrier_id is not None:
        profile_id = save_profile(
            carrier_id=carrier_id, headers=headers, column_map=column_map,
            transforms=transforms, confirmed_by=confirmed_by,
            source_job_id=source_job_id, conn=conn)
    global_ids = save_global_aliases(
        column_map, confirmed_by=confirmed_by, source_job_id=source_job_id,
        source_carrier_id=carrier_id, conn=conn)
    return {"profile_id": profile_id, "global_alias_ids": global_ids}


def list_global_aliases(*, conn: sqlite3.Connection | None = None) -> list[dict]:
    with _conn(conn) as active:
        rows = active.execute(
            "SELECT g.*, c.name AS carrier_name, j.status AS source_job_status"
            " FROM global_column_alias g"
            " LEFT JOIN carriers c ON c.id = g.source_carrier_id"
            " LEFT JOIN jobs j ON j.id = g.source_job_id"
            " ORDER BY g.id DESC").fetchall()
    out = []
    for row in rows:
        item = dict(row)
        item["review_needed"] = bool(
            item.get("active") and item.get("source_job_status") in ("failed", "rolled_back")
            and not item.get("reviewed_at"))
        out.append(item)
    return out


def get_global_alias(alias_id: int, *,
                     conn: sqlite3.Connection | None = None) -> dict | None:
    with _conn(conn) as active:
        row = active.execute("SELECT * FROM global_column_alias WHERE id=?",
                             (alias_id,)).fetchone()
    return dict(row) if row else None


def set_global_alias_active(alias_id: int, active: int | bool | None = None, *,
                            conn: sqlite3.Connection | None = None) -> bool:
    return _set_active("global_column_alias", alias_id, active, conn)


def mark_global_alias_reviewed(alias_id: int, *, actor: str,
                               conn: sqlite3.Connection | None = None) -> bool:
    with _conn(conn) as active, active:
        cur = active.execute(
            "UPDATE global_column_alias SET reviewed_at=?, reviewed_by=? WHERE id=?",
            (db.now_utc(), actor, alias_id))
        return cur.rowcount == 1


def global_alias_map(*, conn: sqlite3.Connection | None = None) -> dict[str, str]:
    """Active global aliases as ``{normalized_source_header: canonical_target}``."""
    with _conn(conn) as active:
        rows = active.execute(
            "SELECT source_norm, target FROM global_column_alias"
            " WHERE active=1 ORDER BY id DESC").fetchall()
    out: dict[str, str] = {}
    for row in rows:
        out.setdefault(str(row["source_norm"]), str(row["target"]))
    return out


def resolve_global_columns(headers, *,
                           conn: sqlite3.Connection | None = None) -> dict[str, str]:
    """Resolve template targets using learned global aliases first, then built-in aliases.

    Returns ``{target: source_header_or_empty}`` for every mapping target. Only callers that
    check the required targets should use the result as an automatic mapping.
    """
    from mapper import BUILTIN_ALIASES

    aliases = global_alias_map(conn=conn)
    normalised = [(normalize_header(header), str(header)) for header in headers]

    def _norm_name(name: str) -> str:
        return " ".join(str(name or "").replace("\ufeff", "").replace("_", " ")
                        .strip().lower().split())

    builtin = {target: [_norm_name(name) for name in names]
               for target, names in BUILTIN_ALIASES.items()}

    resolved: dict[str, str] = {}
    used: set[int] = set()
    for target in MAPPING_TARGETS:
        for index, (norm, original) in enumerate(normalised):
            if index in used:
                continue
            if aliases.get(norm) == target:
                resolved[target] = original
                used.add(index)
                break
        if target in resolved:
            continue
        for index, (norm, original) in enumerate(normalised):
            if index in used:
                continue
            if norm in builtin.get(target, ()):
                resolved[target] = original
                used.add(index)
                break
    return {target: resolved.get(target, "") for target in MAPPING_TARGETS}


def resolve_global_mapping(headers, *,
                           conn: sqlite3.Connection | None = None) -> dict | None:
    """A full mapping resolved via global aliases when at least one header matched globally.

    Returns ``None`` when no learned alias applies or when a required target is still missing
    (the normal unknown-layout path should handle that instead of producing blank rates).
    """
    aliases = global_alias_map(conn=conn)
    if not any(normalize_header(header) in aliases for header in headers):
        return None
    resolved = resolve_global_columns(headers, conn=conn)
    if any(not resolved.get(target) for target in REQUIRED_TARGETS):
        return None
    return resolved


def save_profile(*, carrier_id: int | None, column_map: dict, transforms: dict | None = None,
                 headers=None, fingerprint: str | None = None, confirmed_by: str,
                 source_job_id: int | None = None,
                 conn: sqlite3.Connection | None = None) -> int:
    """Create a new active profile for ``carrier_id`` (retiring the previous active one)."""
    if carrier_id is None:
        raise ValueError("a header profile must be scoped to a carrier")
    missing = [target for target in REQUIRED_TARGETS
               if not str((column_map or {}).get(target) or "").strip()]
    if missing:
        raise ValueError(f"mapping is missing required target(s): {', '.join(missing)}")
    if fingerprint is None:
        if headers is None:
            raise ValueError("either headers or fingerprint is required")
        fingerprint = header_fingerprint(headers)
    cleaned_map = {canonical: (str(column_map.get(canonical)).strip()
                               if str(column_map.get(canonical) or "").strip() else None)
                   for canonical in MAPPING_TARGETS}
    transforms = transforms or {}
    stamp = db.now_utc()
    with _conn(conn) as active, active:
        active.execute(
            "UPDATE header_profile SET active=0 WHERE carrier_id=? AND fingerprint=? AND active=1",
            (int(carrier_id), fingerprint))
        cur = active.execute(
            "INSERT INTO header_profile"
            " (carrier_id, fingerprint, column_map_json, transforms_json, confirmed_by,"
            "  confirmed_at, source_job_id, active) VALUES (?, ?, ?, ?, ?, ?, ?, 1)",
            (int(carrier_id), fingerprint, json.dumps(cleaned_map),
             json.dumps(transforms) if transforms else None, confirmed_by, stamp,
             source_job_id))
        return int(cur.lastrowid)


def get_profile(profile_id: int, *,
                conn: sqlite3.Connection | None = None) -> dict | None:
    with _conn(conn) as active:
        row = active.execute("SELECT * FROM header_profile WHERE id=?",
                             (profile_id,)).fetchone()
    return _profile_row(row) if row else None


def list_profiles(*, conn: sqlite3.Connection | None = None) -> list[dict]:
    with _conn(conn) as active:
        rows = active.execute(
            "SELECT p.*, c.name AS carrier_name, j.status AS source_job_status"
            " FROM header_profile p LEFT JOIN carriers c ON c.id = p.carrier_id"
            " LEFT JOIN jobs j ON j.id = p.source_job_id ORDER BY p.id DESC").fetchall()
    return [_profile_row(row, review=True) for row in rows]


def set_profile_active(profile_id: int, active: int | bool | None = None, *,
                       conn: sqlite3.Connection | None = None) -> bool:
    return _set_active("header_profile", profile_id, active, conn)


def save_alias(*, alias: str, trunk_id: int, carrier_id: int | None = None,
               sender_domain: str | None = None, confirmed_by: str,
               source_job_id: int | None = None,
               conn: sqlite3.Connection | None = None) -> int:
    cleaned = normalize_alias(alias)
    if not cleaned:
        raise ValueError("alias text is required")
    domain = normalize_alias(sender_domain) if sender_domain else None
    if carrier_id is None and not domain:
        raise ValueError("an alias must be scoped to a carrier or sender domain (never global)")
    stamp = db.now_utc()
    with _conn(conn) as active, active:
        cur = active.execute(
            "INSERT INTO trunk_alias"
            " (alias, carrier_id, sender_domain, trunk_id, confirmed_by, confirmed_at,"
            "  source_job_id, active) VALUES (?, ?, ?, ?, ?, ?, ?, 1)",
            (cleaned, carrier_id, domain, int(trunk_id), confirmed_by, stamp,
             source_job_id))
        return int(cur.lastrowid)


def get_alias(alias_id: int, *, conn: sqlite3.Connection | None = None) -> dict | None:
    with _conn(conn) as active:
        row = active.execute("SELECT * FROM trunk_alias WHERE id=?",
                             (alias_id,)).fetchone()
    return dict(row) if row else None


def list_aliases(*, conn: sqlite3.Connection | None = None) -> list[dict]:
    with _conn(conn) as active:
        rows = active.execute(
            "SELECT a.*, t.name AS trunk_name, c.name AS carrier_name,"
            " j.status AS source_job_status FROM trunk_alias a"
            " LEFT JOIN trunks t ON t.id = a.trunk_id"
            " LEFT JOIN carriers c ON c.id = a.carrier_id"
            " LEFT JOIN jobs j ON j.id = a.source_job_id ORDER BY a.id DESC").fetchall()
        out = []
        for row in rows:
            item = dict(row)
            item["review_needed"] = bool(
                item["active"] and item.get("source_job_status") in ("failed", "rolled_back")
                and not item.get("reviewed_at"))
            out.append(item)
        return out


def set_alias_active(alias_id: int, active: int | bool | None = None, *,
                     conn: sqlite3.Connection | None = None) -> bool:
    return _set_active("trunk_alias", alias_id, active, conn)


def find_alias(alias: str, *, carrier_id: int | None = None,
               sender_domain: str | None = None,
               conn: sqlite3.Connection | None = None) -> dict | None:
    """Resolve a scoped alias to its trunk; never matches globally."""
    cleaned = normalize_alias(alias)
    if not cleaned or (carrier_id is None and not sender_domain):
        return None
    with _conn(conn) as active:
        if carrier_id is not None:
            row = active.execute(
                "SELECT * FROM trunk_alias WHERE alias=? AND carrier_id=? AND active=1"
                " ORDER BY id DESC LIMIT 1", (cleaned, int(carrier_id))).fetchone()
        else:
            row = active.execute(
                "SELECT * FROM trunk_alias WHERE alias=? AND sender_domain=? AND active=1"
                " ORDER BY id DESC LIMIT 1",
                (cleaned, normalize_alias(sender_domain))).fetchone()
    return dict(row) if row else None


def _set_active(table: str, row_id: int, active: int | bool | None,
                conn: sqlite3.Connection | None) -> bool:
    with _conn(conn) as connection, connection:
        row = connection.execute(f"SELECT active FROM {table} WHERE id=?",
                                 (row_id,)).fetchone()
        if row is None:
            return False
        target = (0 if row["active"] else 1) if active is None else (1 if active else 0)
        cur = connection.execute(f"UPDATE {table} SET active=? WHERE id=?", (target, row_id))
        return cur.rowcount == 1


def _profile_row(row, *, review: bool = False) -> dict:
    item = dict(row)
    try:
        item["column_map"] = json.loads(item.get("column_map_json") or "{}")
    except ValueError:
        item["column_map"] = {}
    try:
        item["transforms"] = (json.loads(item["transforms_json"])
                              if item.get("transforms_json") else {})
    except ValueError:
        item["transforms"] = {}
    if review:
        item["review_needed"] = bool(
            item.get("active") and item.get("source_job_status") in ("failed", "rolled_back")
            and not item.get("reviewed_at"))
    return item


def mark_profile_reviewed(profile_id: int, *, actor: str,
                          conn: sqlite3.Connection | None = None) -> bool:
    with _conn(conn) as active, active:
        cur = active.execute(
            "UPDATE header_profile SET reviewed_at=?, reviewed_by=? WHERE id=?",
            (db.now_utc(), actor, profile_id))
        return cur.rowcount == 1


def mark_alias_reviewed(alias_id: int, *, actor: str,
                        conn: sqlite3.Connection | None = None) -> bool:
    with _conn(conn) as active, active:
        cur = active.execute(
            "UPDATE trunk_alias SET reviewed_at=?, reviewed_by=? WHERE id=?",
            (db.now_utc(), actor, alias_id))
        return cur.rowcount == 1


def rows_for_job(job_id: int, *, conn: sqlite3.Connection | None = None) -> dict:
    """Active learned rows sourced from this job, for the keep/disable prompt."""
    with _conn(conn) as active:
        profiles = active.execute(
            "SELECT p.*, c.name AS carrier_name, j.status AS source_job_status"
            " FROM header_profile p LEFT JOIN carriers c ON c.id = p.carrier_id"
            " LEFT JOIN jobs j ON j.id = p.source_job_id"
            " WHERE p.source_job_id=? AND p.active=1 ORDER BY p.id",
            (job_id,)).fetchall()
        aliases = active.execute(
            "SELECT a.*, t.name AS trunk_name, c.name AS carrier_name,"
            " j.status AS source_job_status FROM trunk_alias a"
            " LEFT JOIN trunks t ON t.id = a.trunk_id"
            " LEFT JOIN carriers c ON c.id = a.carrier_id"
            " LEFT JOIN jobs j ON j.id = a.source_job_id"
            " WHERE a.source_job_id=? AND a.active=1 ORDER BY a.id",
            (job_id,)).fetchall()
        global_aliases = active.execute(
            "SELECT g.*, c.name AS carrier_name, j.status AS source_job_status"
            " FROM global_column_alias g"
            " LEFT JOIN carriers c ON c.id = g.source_carrier_id"
            " LEFT JOIN jobs j ON j.id = g.source_job_id"
            " WHERE g.source_job_id=? AND g.active=1 ORDER BY g.id",
            (job_id,)).fetchall()
    profile_items = []
    for row in profiles:
        item = _profile_row(row, review=True)
        mapped = {key: value for key, value in item["column_map"].items() if value}
        item["summary"] = ", ".join(f"{key}<-{value}" for key, value in mapped.items())
        profile_items.append(item)
    alias_items = []
    for row in aliases:
        item = dict(row)
        item["review_needed"] = bool(
            item.get("source_job_status") in ("failed", "rolled_back")
            and not item.get("reviewed_at"))
        scope = []
        if item.get("carrier_name"):
            scope.append(f"carrier: {item['carrier_name']}")
        if item.get("sender_domain"):
            scope.append(f"domain: {item['sender_domain']}")
        item["summary"] = " / ".join(scope) + (f" -> {item['trunk_name']}"
                                              if item.get("trunk_name") else "")
        alias_items.append(item)
    global_items = []
    for row in global_aliases:
        item = dict(row)
        item["review_needed"] = bool(
            item.get("source_job_status") in ("failed", "rolled_back")
            and not item.get("reviewed_at"))
        item["summary"] = f"{item['target']}<-{item.get('source_header') or item['source_norm']}"
        global_items.append(item)
    return {"profiles": profile_items, "aliases": alias_items,
            "global_aliases": global_items}
