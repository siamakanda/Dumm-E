"""Worker heartbeat and system facts for the dashboard (DASHBOARD_PLAN §7.1, §7.12)."""
from __future__ import annotations

import datetime as dt
import json
import os
import platform
import shutil
import socket
import sqlite3
from contextlib import contextmanager
from pathlib import Path

import config
import db

HEARTBEAT_KEY = "worker_heartbeat"


@contextmanager
def _conn(conn: sqlite3.Connection | None):
    owned = conn is None
    active = conn or db.connect()
    try:
        yield active
    finally:
        if owned:
            active.close()


def write_heartbeat(now: str | None = None, *,
                    conn: sqlite3.Connection | None = None) -> str:
    stamp = now or db.now_utc()
    with _conn(conn) as active, active:
        active.execute(
            "INSERT INTO settings(key, value) VALUES(?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (HEARTBEAT_KEY, stamp),
        )
    return stamp


def heartbeat(*, conn: sqlite3.Connection | None = None) -> str | None:
    with _conn(conn) as active:
        row = active.execute("SELECT value FROM settings WHERE key=?",
                             (HEARTBEAT_KEY,)).fetchone()
        return str(row[0]) if row else None


def worker_state(now: str | None = None, *,
                 conn: sqlite3.Connection | None = None) -> tuple[str, str, int | None]:
    """``(level, message, age_seconds)``: ok <120s, warn <300s, fail when older or missing."""
    current = _parse(now) or dt.datetime.now(dt.timezone.utc)
    stamp = heartbeat(conn=conn)
    seen = _parse(stamp)
    if seen is None:
        return "fail", "Worker has never checked in", None
    age = max(0, int((current - seen).total_seconds()))
    if age < config.HEARTBEAT_OK_SECONDS:
        return "ok", f"Worker OK (last tick {age}s ago)", age
    if age < config.HEARTBEAT_WARN_SECONDS:
        return "warn", f"Heartbeat stale ({age}s ago)", age
    return "fail", f"Worker down (last heartbeat {age}s ago)", age


def background_activity(now: str | None = None, *,
                        conn: sqlite3.Connection | None = None) -> dict:
    """Human-readable worker/background activity for the header activity pill."""
    with _conn(conn) as active:
        level, message, age = worker_state(now, conn=active)
        items: list[str] = []
        try:
            rows = active.execute(
                "SELECT key, value FROM settings"
                " WHERE key LIKE 'job_progress:%' OR key LIKE 'diff_progress:%'").fetchall()
            for row in rows:
                try:
                    data = json.loads(row[1])
                except (TypeError, ValueError):
                    continue
                if not isinstance(data, dict) or data.get("state") not in ("queued", "running"):
                    continue
                job_id = str(row[0]).split(":", 1)[-1]
                if str(row[0]).startswith("job_progress:"):
                    position, total = data.get("position"), data.get("total")
                    progress = f" ({position or 0}/{total})" if total else ""
                    items.append(f"Converting job #{job_id}{progress}")
                else:
                    rows_read = data.get("rows")
                    extra = f" ({rows_read} rows)" if rows_read else ""
                    items.append(f"Computing diff for job #{job_id}{extra}")
            cmd_rows = active.execute(
                "SELECT kind, status, COUNT(*) AS n FROM commands"
                " WHERE status IN ('pending', 'running') GROUP BY kind, status").fetchall()
            for row in cmd_rows:
                state = "running" if row["status"] == "running" else "queued"
                count = int(row["n"] or 0)
                label = row["kind"] + (f" x{count}" if count > 1 else "")
                items.append(f"Command {label} ({state})")
            received = int(active.execute(
                "SELECT COUNT(*) FROM jobs WHERE status='received'").fetchone()[0] or 0)
            if received and not any(item.startswith("Converting") for item in items):
                items.append(f"Processing {received} received job(s)")
            pending_uploads = int(active.execute(
                "SELECT COUNT(*) FROM jobs WHERE status='approved'").fetchone()[0] or 0)
            if pending_uploads and not any(item.startswith("Publishing") for item in items):
                items.append(f"Publishing {pending_uploads} approved job(s)")
        except sqlite3.Error:
            pass
    if level == "fail":
        return {"busy": False, "level": "fail", "label": "Worker down",
                "items": [], "worker_level": level, "message": message}
    busy = bool(items)
    label = " · ".join(items) if items else "Worker idle"
    return {"busy": busy, "level": "busy" if busy else "ok", "label": label,
            "items": items, "worker_level": level, "message": message}


def system_info(*, conn: sqlite3.Connection | None = None) -> dict:
    """Small read-only facts for the /system page: app diagnostics + host health."""
    from ui import APP_VERSION

    with _conn(conn) as active:
        pending = active.execute(
            "SELECT COUNT(*) FROM commands WHERE status='pending'").fetchone()[0]
        running = active.execute(
            "SELECT COUNT(*) FROM commands WHERE status='running'").fetchone()[0]
    db_path = Path(config.ASSIGNMENTS_DB)
    db_bytes = db_path.stat().st_size if db_path.is_file() else 0
    disk_total = disk_used = disk_free = 0
    disk_free_pct = disk_used_pct = 0.0
    try:
        usage = shutil.disk_usage(config.DATA_DIR)
        disk_total, disk_free = int(usage.total), int(usage.free)
        disk_used = max(0, disk_total - disk_free)
        if disk_total:
            disk_free_pct = round(100 * disk_free / disk_total, 1)
            disk_used_pct = round(100 * disk_used / disk_total, 1)
    except OSError:
        pass
    mem_total, mem_available, mem_used, mem_pct, swap_total, swap_used, swap_pct = (
        _memory_info())
    cpu_count = max(1, int(os.cpu_count() or 1))
    load_1, load_5, load_15 = _load_average()
    load_pct = (round(100.0 * load_1 / cpu_count, 1)
                if load_1 is not None else None)
    uptime_seconds = _uptime_seconds()
    try:
        hostname = socket.gethostname() or "unknown"
    except OSError:
        hostname = "unknown"
    platform_label = " ".join(
        part for part in (platform.system(), platform.release()) if part).strip()
    return {
        "version": APP_VERSION,
        "db_path": str(db_path),
        "db_bytes": db_bytes,
        "disk_free_bytes": disk_free,
        "disk_free_pct": disk_free_pct,
        "disk_total_bytes": disk_total,
        "disk_used_bytes": disk_used,
        "disk_used_pct": disk_used_pct,
        "pending_commands": int(pending),
        "running_commands": int(running),
        "cpu_count": cpu_count,
        "load_1": load_1,
        "load_5": load_5,
        "load_15": load_15,
        "cpu_load_pct": load_pct,
        "memory_total_bytes": mem_total,
        "memory_available_bytes": mem_available,
        "memory_used_bytes": mem_used,
        "memory_percent": mem_pct,
        "swap_total_bytes": swap_total,
        "swap_used_bytes": swap_used,
        "swap_percent": swap_pct,
        "uptime_seconds": uptime_seconds,
        "uptime_label": _format_uptime(uptime_seconds),
        "hostname": hostname,
        "platform_label": platform_label or platform.system() or "Unknown",
        "architecture": platform.machine() or "",
        "python_version": platform.python_version(),
        "data_dir": str(config.DATA_DIR),
    }


def _memory_info() -> tuple[int, int, int, float, int, int, float]:
    """Linux /proc/meminfo totals in bytes; zeros (unavailable) on other hosts."""
    values: dict[str, int] = {}
    try:
        lines = Path("/proc/meminfo").read_text(encoding="utf-8").splitlines()
    except OSError:
        return 0, 0, 0, 0.0, 0, 0, 0.0
    for line in lines:
        key, _, rest = line.partition(":")
        fields = rest.split()
        if not fields:
            continue
        try:
            amount = int(fields[0])
        except ValueError:
            continue
        if len(fields) > 1 and fields[1].lower() == "kb":
            amount *= 1024
        values[key.strip()] = amount
    total = values.get("MemTotal", 0)
    available = values.get("MemAvailable")
    if available is None:
        available = (values.get("MemFree", 0) + values.get("Buffers", 0)
                     + values.get("Cached", 0))
    used = max(0, total - available) if total else 0
    percent = round(100 * used / total, 1) if total else 0.0
    swap_total = values.get("SwapTotal", 0)
    swap_used = max(0, swap_total - values.get("SwapFree", 0)) if swap_total else 0
    swap_pct = round(100 * swap_used / swap_total, 1) if swap_total else 0.0
    return total, max(0, available), used, percent, swap_total, swap_used, swap_pct


def _load_average() -> tuple[float | None, float | None, float | None]:
    try:
        one, five, fifteen = os.getloadavg()
    except (AttributeError, OSError):
        return None, None, None
    return round(float(one), 2), round(float(five), 2), round(float(fifteen), 2)


def _uptime_seconds() -> int | None:
    try:
        raw = Path("/proc/uptime").read_text(encoding="utf-8").split()[0]
        return max(0, int(float(raw)))
    except (OSError, ValueError, IndexError):
        return None


def _format_uptime(seconds: int | None) -> str | None:
    if seconds is None:
        return None
    days, remainder = divmod(max(0, int(seconds)), 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes, secs = divmod(remainder, 60)
    if days:
        return f"{days}d {hours}h {minutes}m"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m {secs}s"


def _parse(value: str | None) -> dt.datetime | None:
    if not value:
        return None
    try:
        return dt.datetime.strptime(value, config.UTC_FORMAT).replace(tzinfo=dt.timezone.utc)
    except (TypeError, ValueError):
        return None
