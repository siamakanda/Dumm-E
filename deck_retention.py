"""Rate-deck retention across switchportal and local archives (dry-run safe).

Only decks whose creation is recorded in the local Dumm-E deck ledger are ever considered.
Keeps every currently assigned deck, every deck referenced by a pending/running assignment or
non-terminal job, plus the newest ``DECK_KEEP_PER_TRUNK`` Dumm-E decks per trunk. Unmapped or
ambiguous decks are skipped rather than guessed.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import sqlite3
from pathlib import Path

import config
import db
import deck_ownership
import directory

_NON_TERMINAL_JOB_STATUSES = (
    "draft", "received", "needs_input", "ready_for_review", "approved", "scheduled", "active",
)


def load_created_decks(*, path: str | Path | None = None,
                       conn: sqlite3.Connection | None = None) -> dict[int, dict]:
    """Deck ids Dumm-E created, from the response ledger plus existing jobs."""
    entries: dict[int, dict] = {}
    ledger = Path(path or config.DECK_RESPONSES)
    if ledger.is_file():
        try:
            lines = ledger.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            lines = []
        for line in lines:
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if not isinstance(record, dict):
                continue
            try:
                deck_id = int(record["id"])
            except (KeyError, TypeError, ValueError):
                continue
            entry = entries.setdefault(deck_id, {"id": deck_id})
            for key in ("name", "created_at", "trunk_id", "trunk_name"):
                if record.get(key) is not None and entry.get(key) is None:
                    entry[key] = record[key]
    owned = conn is None
    active = conn or db.connect()
    try:
        rows = active.execute(
            "SELECT id, trunk_id, switch_deck_id, requested_deck_name, created_at"
            " FROM jobs WHERE switch_deck_id IS NOT NULL").fetchall()
        try:
            owned_rows = active.execute(
                "SELECT deck_id, name, job_id, created_at FROM owned_decks").fetchall()
        except sqlite3.OperationalError:
            owned_rows = []
    finally:
        if owned:
            active.close()
    job_trunk = {int(row[0]): row[1] for row in rows}
    for row in rows:
        deck_id = int(row[2])
        entry = entries.setdefault(deck_id, {"id": deck_id})
        entry.setdefault("trunk_id", row[1])
        entry.setdefault("name", row[3] or "")
        entry.setdefault("created_at", row[4])
    for row in owned_rows:
        try:
            deck_id = int(row[0])
        except (TypeError, ValueError):
            continue
        entry = entries.setdefault(deck_id, {"id": deck_id})
        if row[1] is not None:
            entry.setdefault("name", row[1])
        entry.setdefault("name", "")
        if row[3]:
            entry.setdefault("created_at", row[3])
        try:
            job_id = int(row[2]) if row[2] is not None else None
        except (TypeError, ValueError):
            job_id = None
        if (job_id is not None and job_id in job_trunk
                and entry.get("trunk_id") is None):
            entry["trunk_id"] = job_trunk[job_id]
    return entries


def _trunk_base(name: str) -> str:
    return re.sub(r"\s*trunk\s*$", "", str(name or "").strip(), flags=re.IGNORECASE).strip()


def _match_trunk(name: str, trunk_names: dict[int, str]) -> tuple[int | None, str]:
    lowered = str(name or "").strip().lower()
    matches = []
    for trunk_id, trunk_name in trunk_names.items():
        base = _trunk_base(trunk_name)
        if base and lowered.startswith(base.lower() + " "):
            matches.append(trunk_id)
    if len(matches) == 1:
        return matches[0], ""
    if len(matches) > 1:
        return None, f"ambiguous trunk match ({matches})"
    return None, "no matching trunk"


def _assigned_deck_ids(portal) -> dict[int, str]:
    assigned: dict[int, str] = {}
    for trunk in portal.list_trunks():
        for field in ("rate_deck_id", "inbound_rate_deck_id"):
            value = trunk.get(field)
            if value is not None:
                try:
                    assigned[int(value)] = str(trunk.get("name") or trunk.get("id"))
                except (TypeError, ValueError):
                    continue
    return assigned


def _scheduled_deck_ids(conn: sqlite3.Connection | None = None) -> set[int]:
    owned = conn is None
    active = conn or db.connect()
    try:
        try:
            rows = active.execute(
                "SELECT DISTINCT deck_id FROM assignments"
                " WHERE status IN ('pending', 'running')").fetchall()
        except sqlite3.OperationalError:
            rows = []
        job_rows = active.execute(
            "SELECT DISTINCT switch_deck_id FROM jobs"
            " WHERE switch_deck_id IS NOT NULL AND status IN ("
            + ",".join("?" * len(_NON_TERMINAL_JOB_STATUSES)) + ")",
            _NON_TERMINAL_JOB_STATUSES).fetchall()
    finally:
        if owned:
            active.close()
    ids = {int(row[0]) for row in rows if row[0] is not None}
    ids.update(int(row[0]) for row in job_rows if row[0] is not None)
    return ids


def plan_deck_prune(portal, *, keep: int | None = None, conn: sqlite3.Connection | None = None,
                    created: dict[int, dict] | None = None) -> dict:
    """Plan switch-deck deletions; never includes protected or non-Dumm-E decks."""
    keep = int(config.DECK_KEEP_PER_TRUNK if keep is None else keep)
    created = created if created is not None else load_created_decks(conn=conn)
    local_trunks = {int(t["id"]): t["name"] for t in directory.list_trunks(conn=conn)}
    live_trunks = {int(t["id"]): t for t in portal.list_trunks()}
    trunk_names = {tid: (live_trunks.get(tid, {}).get("name") or local_trunks.get(tid) or "")
                   for tid in set(local_trunks) | set(live_trunks)}
    portal_decks = {int(d["deck_id"]): d for d in portal.list_decks()}
    assigned = _assigned_deck_ids(portal)
    scheduled = _scheduled_deck_ids(conn)
    protected_ids = set(assigned) | set(scheduled)
    protected_reasons: dict[int, str] = {}
    for deck_id, trunk_name in assigned.items():
        protected_reasons[deck_id] = f"currently assigned to '{trunk_name}'"
    for deck_id in scheduled:
        protected_reasons.setdefault(deck_id, "referenced by a pending/scheduled job")

    by_trunk: dict[int, list[dict]] = {}
    skipped: list[dict] = []
    for deck_id, entry in created.items():
        if deck_id not in portal_decks:
            continue
        trunk_id = entry.get("trunk_id")
        if trunk_id is not None:
            try:
                trunk_id = int(trunk_id)
            except (TypeError, ValueError):
                trunk_id = None
        if trunk_id is None:
            matched, reason = _match_trunk(entry.get("name") or "", trunk_names)
            if matched is None:
                skipped.append({"deck_id": deck_id, "name": entry.get("name"),
                                "reason": reason})
                continue
            trunk_id = matched
        if trunk_id not in trunk_names:
            skipped.append({"deck_id": deck_id, "name": entry.get("name"),
                            "reason": f"trunk {trunk_id} not in directory"})
            continue
        by_trunk.setdefault(trunk_id, []).append({
            "deck_id": deck_id,
            "name": entry.get("name") or portal_decks[deck_id].get("name", ""),
            "created_at": entry.get("created_at") or "",
        })

    deletions: list[dict] = []
    kept: list[dict] = []
    per_trunk: dict[int, dict] = {}
    for trunk_id, decks in sorted(by_trunk.items()):
        ordered = sorted(decks, key=lambda item: (item["created_at"], item["deck_id"]),
                         reverse=True)
        newest = {item["deck_id"] for item in ordered[:keep]}
        trunk_kept = []
        for item in ordered:
            deck_id = item["deck_id"]
            if deck_id in newest:
                kept.append({**item, "trunk_id": trunk_id,
                             "trunk_name": trunk_names[trunk_id],
                             "reason": f"within newest {keep} Dumm-E deck(s) for trunk"})
                trunk_kept.append(deck_id)
            elif deck_id in protected_ids:
                kept.append({**item, "trunk_id": trunk_id,
                             "trunk_name": trunk_names[trunk_id],
                             "reason": protected_reasons.get(deck_id, "protected")})
                trunk_kept.append(deck_id)
            else:
                deletions.append({
                    **item,
                    "trunk_id": trunk_id,
                    "trunk_name": trunk_names[trunk_id],
                    "reason": f"older than newest {keep} Dumm-E deck(s) for trunk",
                })
        per_trunk[trunk_id] = {
            "trunk_name": trunk_names[trunk_id],
            "kept": sorted(trunk_kept),
            "delete": sorted(item["deck_id"] for item in deletions
                             if item["trunk_id"] == trunk_id),
        }
    deletions.sort(key=lambda item: (item["trunk_id"], item["deck_id"]))
    return {
        "keep_per_trunk": keep,
        "created_total": len(created),
        "delete": deletions,
        "kept": kept,
        "skipped": sorted(skipped, key=lambda item: item["deck_id"]),
        "protected_ids": sorted(protected_ids),
        "per_trunk": per_trunk,
    }


def apply_deck_prune(portal, plan: dict, *,
                     conn: sqlite3.Connection | None = None) -> dict:
    """Delete planned switch decks, re-checking live assignments and DB references first."""
    assigned_now = set(_assigned_deck_ids(portal))
    protected_now = assigned_now | _scheduled_deck_ids(conn)
    deleted: list[dict] = []
    refused: list[dict] = []
    errors: list[dict] = []
    for item in plan.get("delete", []):
        deck_id = int(item["deck_id"])
        if deck_id in protected_now:
            reason = ("became assigned before deletion" if deck_id in assigned_now
                      else "became referenced by a pending/scheduled job before deletion")
            refused.append({**item, "reason": reason})
            continue
        try:
            ok = portal.delete_rate_deck(deck_id)
        except Exception as exc:  # noqa: BLE001 - report per-deck error, continue
            errors.append({"deck_id": deck_id, "name": item.get("name"),
                           "error": str(exc)})
            continue
        if ok:
            deck_ownership.forget(deck_id)
            deleted.append(item)
        else:
            errors.append({"deck_id": deck_id, "name": item.get("name"),
                           "error": "delete_rate_deck returned false"})
    return {"deleted": deleted, "refused": refused, "errors": errors,
            "deleted_at": dt.datetime.now(dt.timezone.utc).strftime(config.UTC_FORMAT)}
