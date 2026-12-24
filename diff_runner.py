"""Worker-side rate diff: converted deck vs the deck currently assigned on the switch (I4).

Stores per-prefix rows in ``job_diff_rows`` and a summary in ``job_diff_summary``. If the active
deck cannot be read, the summary records ``unavailable`` + the error so the web can block approval.
"""
from __future__ import annotations

import csv
import gzip
import hashlib
import inspect
import json
import os
import time
from decimal import Decimal, InvalidOperation
from pathlib import Path

import config
import db
import health
import jobs
import portal_health
import prefixes
import timing
from portal import PortalContractError, kind_label

RATE_COLUMNS = ("inter_rate", "intra_rate", "indeterminate_rate")
TERM_COLUMNS = ("connect_fee", "init_duration", "increment", "grace_time")
_SIGNATURE_FIELDS = ("id", "name", "type", "mode", "currency", "enabled", "lrn_billing",
                     "effective_date", "billing_cycle", "rate_count", "prefix_count",
                     "updated_at", "modified_at")
_ROWS_CACHE: dict[tuple[str, int], tuple[float, list[dict], dict | None]] = {}


def clear_cache() -> None:
    """Forget cached active-deck rows (memory only; disk cache persists for the worker)."""
    _ROWS_CACHE.clear()


def _cache_path(base_url: str, deck_id: int) -> Path:
    digest = hashlib.sha256(f"{base_url}|{int(deck_id)}".encode("utf-8")).hexdigest()[:20]
    return Path(config.DIFF_CACHE_DIR) / f"rows-{digest}.json.gz"


def _read_disk_cache(path: Path, ttl: int,
                     now: float) -> tuple[float, list[dict], dict | None] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    if ttl <= 0 or now - stat.st_mtime >= ttl:
        path.unlink(missing_ok=True)
        return None
    try:
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError, EOFError):
        path.unlink(missing_ok=True)
        return None
    if isinstance(data, list):
        return stat.st_mtime, data, None
    if not isinstance(data, dict) or not isinstance(data.get("rows"), list):
        path.unlink(missing_ok=True)
        return None
    signature = data.get("signature") if isinstance(data.get("signature"), dict) else None
    return stat.st_mtime, data["rows"], signature


def _write_disk_cache(path: Path, rows: list[dict],
                      signature: dict | None = None) -> None:
    temporary = path.with_name(path.name + ".tmp")
    payload = {"version": 2, "signature": signature, "rows": rows}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with gzip.open(temporary, "wt", encoding="utf-8") as handle:
            json.dump(payload, handle, separators=(",", ":"))
        os.replace(temporary, path)
    except OSError:
        temporary.unlink(missing_ok=True)


def _prune_disk_cache(directory: Path, ttl: int, now: float) -> None:
    if ttl <= 0:
        return
    try:
        files = list(directory.glob("rows-*.json.gz"))
    except OSError:
        return
    for file in files:
        try:
            if now - file.stat().st_mtime >= ttl:
                file.unlink(missing_ok=True)
        except OSError:
            pass


def _deck_signature(portal, deck_id: int) -> dict | None:
    getter = getattr(portal, "get_deck", None)
    if not callable(getter):
        return None
    try:
        deck = getter(deck_id)
    except Exception:  # noqa: BLE001 - a cheap metadata check must not break the diff
        return None
    if not isinstance(deck, dict):
        return None
    signature = {key: deck.get(key) for key in _SIGNATURE_FIELDS if key in deck}
    return signature or None


def _cache_matches_deck(portal, deck_id: int, rows: list[dict],
                        signature: dict | None = None) -> bool:
    """Invalidate a snapshot when deck metadata (count/updated/etc) changed or count differs."""
    current = _deck_signature(portal, deck_id)
    if signature is not None and current is not None:
        if current != signature:
            return False
        rate_count = current.get("rate_count")
        if rate_count is not None:
            try:
                if int(rate_count) != len(rows):
                    return False
            except (TypeError, ValueError):
                pass
        return True
    getter = getattr(portal, "get_deck_row_count", None)
    if not callable(getter):
        return True
    try:
        actual = getter(deck_id)
    except Exception:  # noqa: BLE001 - keep the cache if the cheap check cannot run
        return True
    if actual is None:
        return True
    try:
        return int(actual) == len(rows)
    except (TypeError, ValueError):
        return True


def _active_rows(portal, deck_id: int, *, on_progress=None) -> list[dict]:
    base_url = str(getattr(config, "BASE_URL", ""))
    key = (base_url, int(deck_id))
    ttl = int(config.DIFF_CACHE_SECONDS)
    now = time.time()
    path = _cache_path(base_url, deck_id)
    if ttl > 0:
        for stale_key in [name for name, entry in _ROWS_CACHE.items()
                          if now - entry[0] >= ttl]:
            _ROWS_CACHE.pop(stale_key, None)
        cached = _ROWS_CACHE.get(key)
        if cached and now - cached[0] < ttl:
            return cached[1]
        disk = _read_disk_cache(path, ttl, now)
        if disk is not None:
            mtime, rows, signature = disk
            if _cache_matches_deck(portal, deck_id, rows, signature):
                _ROWS_CACHE[key] = (mtime, rows, signature)
                return rows
            path.unlink(missing_ok=True)
    if on_progress is not None and _supports_progress(portal):
        rows = portal.get_deck_rows(deck_id, on_progress=on_progress)
    else:
        rows = portal.get_deck_rows(deck_id)
    if ttl > 0 and rows is not None:
        rows_list = list(rows)
        signature = _deck_signature(portal, deck_id)
        _ROWS_CACHE[key] = (now, rows_list, signature)
        _write_disk_cache(path, rows_list, signature)
        _prune_disk_cache(path.parent, ttl, now)
    return rows


def cache_converted_deck(deck_id: int, converted_paths, *, portal=None) -> int:
    """Pre-warm the active-deck cache for a newly uploaded deck from its converted CSV(s)."""
    rows: list[dict] = []
    for path in converted_paths or ():
        try:
            with open(path, encoding="utf-8", newline="") as handle:
                for row in csv.DictReader(handle):
                    prefix = str(row.get("prefix") or "").strip()
                    if not prefix:
                        continue
                    rows.append({
                        "prefix": prefix,
                        **{column: ("" if row.get(column) is None
                                    else str(row.get(column)).strip())
                           for column in (*RATE_COLUMNS, *TERM_COLUMNS)},
                    })
        except OSError:
            continue
    if not rows:
        return 0
    ttl = int(config.DIFF_CACHE_SECONDS)
    if ttl <= 0:
        return len(rows)
    base_url = str(getattr(config, "BASE_URL", ""))
    now = time.time()
    signature = _deck_signature(portal, deck_id) if portal is not None else None
    key = (base_url, int(deck_id))
    _ROWS_CACHE[key] = (now, rows, signature)
    path = _cache_path(base_url, deck_id)
    _write_disk_cache(path, rows, signature)
    _prune_disk_cache(path.parent, ttl, now)
    return len(rows)


def _supports_progress(portal) -> bool:
    try:
        return "on_progress" in inspect.signature(portal.get_deck_rows).parameters
    except (TypeError, ValueError):
        return False


def compute_diff(portal, job_id: int, *, conn=None, now: str | None = None,
                 progress=None) -> dict:
    owned = conn is None
    active = conn or db.connect()
    try:
        job = jobs.get_job(job_id, conn=active)
        if job is None:
            raise LookupError(f"job {job_id} not found")
        converted = [f["path"] for f in jobs.list_files(job_id, conn=active)
                     if f["role"] == "converted"]
        with timing.timed("converted_read", scope="diff", job_id=job_id):
            new_map = _converted_map(converted)
        stamp = now or db.now_utc()

        active_id = None
        active_rows = []
        error = None
        prior = jobs.get_diff_summary(job_id, conn=active)
        attempts = 1
        if prior and (prior.get("counts") or {}).get("unavailable"):
            attempts = int((prior.get("counts") or {}).get("attempts", 1)) + 1
        last_beat = [time.monotonic()]

        def touch(count=None):
            moment = time.monotonic()
            if moment - last_beat[0] >= 15:
                health.write_heartbeat(conn=active)
                last_beat[0] = moment
            if progress is not None:
                try:
                    progress(count)
                except Exception:  # noqa: BLE001 - UI progress must never break the diff
                    pass

        try:
            health.write_heartbeat(conn=active)
            with timing.timed("fetch_active_deck", scope="diff", job_id=job_id):
                active_id = _active_deck_id(portal, job.get("trunk_id"))
                if active_id is not None:
                    active_rows = _active_rows(portal, active_id, on_progress=touch)
                    for method, path in (
                        ("GET", f"rate-decks/{active_id}"),
                        ("GET", f"rate-decks/{active_id}/rates"),
                        ("POST", f"rate-decks/{active_id}/rates/export"),
                    ):
                        try:
                            portal_health.clear_operation_failure(
                                method=method, path=path, now=now)
                        except Exception:  # noqa: BLE001 - health reporting is best-effort
                            pass
            if progress is not None:
                try:
                    progress(len(active_rows))
                except Exception:  # noqa: BLE001
                    pass
            health.write_heartbeat(conn=active)
        except Exception as exc:  # noqa: BLE001 - unreadable active deck blocks approval
            error = str(exc)
            if portal_health.is_recordable_failure(exc):
                try:
                    portal_health.note_operation_failure(exc, now=now)
                except Exception:  # noqa: BLE001 - health reporting is best-effort
                    pass
                if isinstance(exc, PortalContractError):
                    error = f"{error} [{kind_label(exc.kind)}]"

        if error is not None:
            summary = {
                "active_deck_id": None,
                "counts": {"unavailable": True, "error": error,
                           "prefix_count": len(new_map), "attempts": attempts},
                "avg_change_pct": None, "billing_terms_changed": 0,
                "computed_at": stamp,
            }
            if not _still_current(active, job_id, converted):
                return {**summary, "stale": True,
                        "counts": {**summary["counts"], "stale": True}}
            with timing.timed("save_unavailable", scope="diff", job_id=job_id):
                jobs.save_diff(job_id, summary, [], conn=active)
            return summary

        old_map = _active_map(active_rows)
        with timing.timed("compare", scope="diff", job_id=job_id,
                          prefix_count=len(new_map)):
            rows, counts, avg, terms_changed = compare(old_map, new_map)
        summary = {"active_deck_id": active_id, "counts": counts,
                   "avg_change_pct": avg, "billing_terms_changed": terms_changed,
                   "computed_at": stamp}
        if not _still_current(active, job_id, converted):
            return {**summary, "stale": True,
                    "counts": {**summary["counts"], "stale": True}}
        with timing.timed("save_diff_rows", scope="diff", job_id=job_id,
                          rows=len(rows)):
            jobs.save_diff(job_id, summary, rows, conn=active)
        return summary
    finally:
        if owned:
            active.close()


def _still_current(conn, job_id: int, converted: list[str]) -> bool:
    """Guard against a background diff overwriting a job re-queued while it was fetching."""
    job = jobs.get_job(job_id, conn=conn)
    if not job or job["status"] != "ready_for_review":
        return False
    current = [f["path"] for f in jobs.list_files(job_id, conn=conn)
               if f["role"] == "converted"]
    return current == list(converted)


def compare(old_map: dict, new_map: dict) -> tuple[list[dict], dict, dict, int]:
    """Compare active and converted prefix maps; returns rows, counts, averages, term count."""
    counts = {"new": 0, "removed": 0, "increase": 0, "decrease": 0, "unchanged": 0,
              "terms_changed": 0, "prefix_count": len(new_map),
              "active_prefix_count": len(old_map)}
    rows: list[dict] = []
    samples: dict[str, list[Decimal]] = {column: [] for column in RATE_COLUMNS}

    for prefix in sorted(set(old_map) | set(new_map)):
        old = old_map.get(prefix)
        new = new_map.get(prefix)
        if old is None:
            counts["new"] += 1
            rows.append(_row(prefix, "new", None, new))
            continue
        if new is None:
            counts["removed"] += 1
            rows.append(_row(prefix, "removed", old, None))
            continue
        deltas: dict[str, Decimal] = {}
        for column in RATE_COLUMNS:
            old_value, new_value = _dec(old.get(column)), _dec(new.get(column))
            if old_value is not None and new_value is not None:
                deltas[column] = new_value - old_value
                if old_value != 0:
                    samples[column].append((new_value - old_value) / old_value * Decimal(100))
        changed = [delta for delta in deltas.values() if delta != 0]
        term_changed = _terms_changed(old, new)
        if changed:
            if all(delta > 0 for delta in changed):
                change = "increase"
            elif all(delta < 0 for delta in changed):
                change = "decrease"
            else:
                change = "increase" if sum(changed) >= 0 else "decrease"
            counts[change] += 1
        elif term_changed:
            change = "unchanged_rate_changed_terms"
            counts["unchanged"] += 1
        else:
            change = "unchanged"
            counts["unchanged"] += 1
        if term_changed:
            counts["terms_changed"] += 1
        row = _row(prefix, change, old, new)
        row["pct_inter"] = _pct_between(old.get("inter_rate"), new.get("inter_rate"))
        rows.append(row)

    averages = {
        column: (_fmt_pct(sum(values) / len(values)) if values else None)
        for column, values in samples.items()
    }
    return rows, counts, averages, counts["terms_changed"]


def _active_deck_id(portal, trunk_id):
    if trunk_id is None:
        return None
    getter = getattr(portal, "get_trunk_active_deck_id", None)
    if callable(getter):
        return getter(trunk_id)
    return portal.get_trunk(trunk_id).get("rate_deck_id")


def _converted_map(paths) -> dict[str, dict[str, str]]:
    result: dict[str, dict[str, str]] = {}
    for path in paths or ():
        try:
            with open(path, encoding="utf-8", newline="") as handle:
                for row in csv.DictReader(handle):
                    raw_prefix = str(row.get("prefix") or "").strip()
                    if not raw_prefix:
                        continue
                    prefix = prefixes.split_prefix(raw_prefix)["normalized"]
                    result[prefix] = {
                        key: str(row.get(key) or "").strip()
                        for key in (*RATE_COLUMNS, *TERM_COLUMNS)}
        except OSError:
            continue
    return result


def _active_map(rows) -> dict[str, dict]:
    result: dict[str, dict] = {}
    for row in rows or ():
        raw_prefix = str(row.get("prefix") or "").strip()
        if not raw_prefix:
            continue
        prefix = prefixes.split_prefix(raw_prefix)["normalized"]
        entry = {column: ("" if row.get(column) is None else str(row.get(column)).strip())
                 for column in RATE_COLUMNS}
        entry.update({column: (None if row.get(column) is None
                               else str(row.get(column)).strip())
                      for column in TERM_COLUMNS})
        result[prefix] = entry
    return result


def _row(prefix: str, change: str, old: dict | None, new: dict | None) -> dict:
    def val(source, key):
        return None if source is None else source.get(key)

    return {
        "prefix": prefix, "change": change,
        "old_inter": val(old, "inter_rate"), "new_inter": val(new, "inter_rate"),
        "old_intra": val(old, "intra_rate"), "new_intra": val(new, "intra_rate"),
        "old_indet": val(old, "indeterminate_rate"),
        "new_indet": val(new, "indeterminate_rate"),
        "pct_inter": None,
    }


def _terms_changed(old: dict, new: dict) -> bool:
    for column in TERM_COLUMNS:
        old_value = old.get(column)
        if old_value is None:
            continue                     # active row did not report this term
        if not _term_equal(old_value, new.get(column)):
            return True
    return False


def _term_equal(left, right) -> bool:
    left_dec, right_dec = _dec(left), _dec(right)
    if left_dec is not None and right_dec is not None:
        return left_dec == right_dec
    return str(left or "").strip() == str(right or "").strip()


def _dec(value) -> Decimal | None:
    if value is None:
        return None
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None


def _pct_between(old_text, new_text) -> str | None:
    old_value, new_value = _dec(old_text), _dec(new_text)
    if old_value is None or new_value is None or old_value == 0:
        return None
    return _fmt_pct((new_value - old_value) / old_value * Decimal(100))


def _fmt_pct(value: Decimal) -> str:
    quantized = value.quantize(Decimal("0.01"))
    if quantized == 0:
        quantized = Decimal("0.00")
    return format(quantized, "f")
