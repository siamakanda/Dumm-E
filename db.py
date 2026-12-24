"""SQLite store for dashboard jobs/commands and the shared assignment queue (DASHBOARD_PLAN).

Everything using ``data/dumm_e.db`` opens it through this module, which applies every numbered
``migrations/*.sql`` script once and records it in ``schema_migrations``.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import re
import sqlite3
import threading
from pathlib import Path

import config

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
_INITIALIZED: set[tuple[str, int]] = set()
_INIT_LOCK = threading.Lock()
_FOREIGN_KEYS_PRAGMA = re.compile(
    r"^\s*PRAGMA\s+foreign_keys\s*=\s*(?:ON|OFF|1|0)\s*;?\s*$", re.IGNORECASE)
_ALTER_ADD_COLUMN = re.compile(
    r"^\s*ALTER\s+TABLE\s+[\"`\[]?(?P<table>\w+)[\"`\]]?\s+ADD\s+(?:COLUMN\s+)?"
    r"[\"`\[]?(?P<column>\w+)",
    re.IGNORECASE)


BUSY_TIMEOUT_MS = 30000


def file_key(target: Path) -> tuple[str, int]:
    """Identify an open file path + inode so a replaced database is re-initialised."""
    try:
        inode = target.stat().st_ino
    except OSError:
        inode = 0
    return str(target.resolve()), inode


def now_utc() -> str:
    """The one timestamp format the store writes: ISO-8601 UTC, second precision, trailing Z."""
    return dt.datetime.now(dt.timezone.utc).strftime(config.UTC_FORMAT)


def open_sqlite(target: Path, *, foreign_keys: bool = True) -> sqlite3.Connection:
    """Open the shared SQLite file with the common pragmas (WAL + busy timeout)."""
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(target, timeout=BUSY_TIMEOUT_MS / 1000)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
    if foreign_keys:
        conn.execute("PRAGMA foreign_keys=ON")
    mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    if str(mode).lower() != "wal":
        conn.execute("PRAGMA journal_mode=WAL")
    return conn


@contextlib.contextmanager
def session(conn: sqlite3.Connection | None = None, *, connect_fn=None):
    """Yield ``conn`` if given, else a fresh connection that is closed afterwards."""
    owned = conn is None
    active = conn or (connect_fn or connect)()
    try:
        yield active
    finally:
        if owned:
            active.close()


def connect(path: str | Path | None = None) -> sqlite3.Connection:
    """Open the store and bring its schema up to date."""
    target = Path(path) if path is not None else Path(config.ASSIGNMENTS_DB)
    conn = open_sqlite(target)
    key = file_key(target)
    if key not in _INITIALIZED:
        with _INIT_LOCK:
            if key not in _INITIALIZED:
                migrate(conn)
                _INITIALIZED.add(key)
    return conn


def migrate(conn: sqlite3.Connection) -> None:
    """Apply every numbered ``migrations/*.sql`` not yet recorded, once, in order.

    Pending migrations run under a single ``BEGIN IMMEDIATE`` transaction: concurrent web/worker
    startups serialize on the write lock and re-read ``schema_migrations`` after acquiring it, and
    a crash rolls back every pending migration together with its bookkeeping row. An ``ADD
    COLUMN`` whose column already exists is skipped, so a database left partially migrated by an
    older build still starts. ``PRAGMA foreign_keys`` is applied before the transaction because
    SQLite ignores it once a transaction is open.
    """
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        " version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)")
    conn.commit()
    scripts = []
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        version = _version_of(path)
        if version is not None:
            scripts.append((path, version))
    applied = {row[0] for row in conn.execute("SELECT version FROM schema_migrations")}
    if all(version in applied for _path, version in scripts):
        return
    pending = []
    for path, version in scripts:
        if version in applied:
            continue
        statements = list(_statements(path.read_text(encoding="utf-8")))
        pending.append((path, version, statements))
        for statement in statements:
            if _FOREIGN_KEYS_PRAGMA.match(statement):
                conn.execute(statement)
    conn.execute("BEGIN IMMEDIATE")
    try:
        applied = {row[0] for row in conn.execute("SELECT version FROM schema_migrations")}
        for _path, version, statements in pending:
            if version in applied:
                continue
            for statement in statements:
                if _FOREIGN_KEYS_PRAGMA.match(statement):
                    continue
                _execute_statement(conn, statement)
            conn.execute("INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                         (version, now_utc()))
            applied.add(version)
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def _statements(sql: str):
    """Split a migration script into individual statements, ignoring comments.

    A small SQL-aware scanner keeps semicolons inside strings, quoted identifiers and comments
    from splitting a statement, so multiple statements on one line and inline comments work too.
    """
    statements: list[str] = []
    buffer: list[str] = []
    state = "normal"
    index = 0
    length = len(sql)
    while index < length:
        char = sql[index]
        nxt = sql[index + 1] if index + 1 < length else ""
        if state == "line_comment":
            if char == "\n":
                buffer.append("\n")
                state = "normal"
            index += 1
            continue
        if state == "block_comment":
            if char == "*" and nxt == "/":
                buffer.append(" ")
                state = "normal"
                index += 2
                continue
            index += 1
            continue
        if state in ("'", '"', "`"):
            buffer.append(char)
            if char == state:
                if nxt == state:
                    buffer.append(nxt)
                    index += 2
                    continue
                state = "normal"
            index += 1
            continue
        if state == "]":
            buffer.append(char)
            if char == "]":
                state = "normal"
            index += 1
            continue
        if char == "-" and nxt == "-":
            state = "line_comment"
            index += 2
            continue
        if char == "/" and nxt == "*":
            state = "block_comment"
            index += 2
            continue
        if char in ("'", '"', "`"):
            state = char
            buffer.append(char)
            index += 1
            continue
        if char == "[":
            state = "]"
            buffer.append(char)
            index += 1
            continue
        buffer.append(char)
        if char == ";":
            candidate = "".join(buffer).strip()
            if candidate and sqlite3.complete_statement(candidate):
                statements.append(candidate)
                buffer = []
        index += 1
    leftover = "".join(buffer).strip()
    if leftover and leftover.strip(" ;"):
        statements.append(leftover)
    return statements


def _execute_statement(conn: sqlite3.Connection, statement: str) -> None:
    match = _ALTER_ADD_COLUMN.match(statement)
    if match and _has_column(conn, match.group("table"), match.group("column")):
        return
    conn.execute(statement)


def _has_column(conn: sqlite3.Connection, table: str, column: str) -> bool:
    rows = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
    return any(str(row[1]).lower() == column.lower() for row in rows)


def _version_of(path: Path) -> int | None:
    head = path.name.split("_", 1)[0]
    return int(head) if head.isdigit() else None


def alive(conn: sqlite3.Connection) -> bool:
    """A cheap read for health/system pages: does the database answer?"""
    try:
        conn.execute("SELECT 1").fetchone()
        return True
    except sqlite3.Error:
        return False
