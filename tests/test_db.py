"""The dashboard database layer: migrations, pragmas, and coexistence with assignments.py."""
import pathlib
import sqlite3
import sys
import threading

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import pytest

import assignments
import db


def test_fresh_database_migrates_the_dashboard_tables(tmp_path):
    conn = db.connect(tmp_path / "dashboard.db")
    try:
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        versions = [row[0] for row in conn.execute(
            "SELECT version FROM schema_migrations ORDER BY version")]
        job_columns = {row[1] for row in conn.execute("PRAGMA table_info(jobs)")}
        profile_columns = {row[1] for row in conn.execute("PRAGMA table_info(header_profile)")}
        alias_columns = {row[1] for row in conn.execute("PRAGMA table_info(trunk_alias)")}
        trunk_columns = {row[1] for row in conn.execute("PRAGMA table_info(trunks)")}
    finally:
        conn.close()

    assert {"settings", "carriers", "trunks", "jobs", "job_files", "job_events",
            "commands", "job_diff_summary", "job_diff_rows",
            "job_validation_findings", "trunk_alias", "header_profile",
            "global_column_alias", "owned_decks", "portal_health", "notifications",
            "email_recipients", "users"} <= tables
    assert {"column_map_json", "transforms_json", "effective_date_source",
            "activate_now", "planned_run_at", "activation_mode", "activation_replace",
            "failure_stage", "archived_at"} <= job_columns
    assert {"reviewed_at", "reviewed_by"} <= profile_columns
    assert {"reviewed_at", "reviewed_by"} <= alias_columns
    assert "default_billing_cycle_source" in trunk_columns
    assert versions == [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15]


def test_migrations_are_idempotent_on_reconnect(tmp_path):
    target = tmp_path / "dashboard.db"
    first = db.connect(target)
    first.close()

    second = db.connect(target)
    try:
        versions = second.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0]
    finally:
        second.close()

    assert versions == 15


def test_pragmas_are_enabled(tmp_path):
    conn = db.connect(tmp_path / "dashboard.db")
    try:
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert mode.lower() == "wal"
    finally:
        conn.close()


def test_schema_setup_runs_once_per_database_path(tmp_path, monkeypatch):
    calls = []
    original = db.migrate

    def counted(conn):
        calls.append(1)
        original(conn)

    monkeypatch.setattr(db, "migrate", counted)
    target = tmp_path / "once.db"
    first = db.connect(target)
    first.close()
    second = db.connect(target)
    second.close()

    assert len(calls) == 1
    third = db.connect(tmp_path / "other.db")
    third.close()
    assert len(calls) == 2


def test_assignments_schema_setup_runs_once_per_database_path(tmp_path, monkeypatch):
    calls = []
    original = assignments._migrate

    def counted(conn):
        calls.append(1)
        original(conn)

    monkeypatch.setattr(assignments, "_migrate", counted)
    target = tmp_path / "queue.db"
    first = assignments.connect(target)
    first.close()
    second = assignments.connect(target)
    second.close()

    assert len(calls) == 1
    third = assignments.connect(tmp_path / "queue2.db")
    third.close()
    assert len(calls) == 2


def test_shares_a_file_with_the_assignments_queue(tmp_path):
    target = tmp_path / "shared.db"
    queue = assignments.connect(target)
    try:
        job_id = assignments.schedule(
            deck_id=412, deck_name="D", trunk_id=87, trunk_name="T",
            run_at="2026-12-01T00:00:00Z")
    finally:
        queue.close()

    conn = db.connect(target)
    try:
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()

    assert job_id == 1
    assert "assignments" in tables and "jobs" in tables


def test_migration_failure_rolls_back_the_whole_pending_set(tmp_path, monkeypatch):
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    (migrations / "001_first.sql").write_text(
        "CREATE TABLE alpha (id INTEGER PRIMARY KEY);\n", encoding="utf-8")
    (migrations / "002_broken.sql").write_text(
        "ALTER TABLE missing_table ADD COLUMN nope TEXT;\n", encoding="utf-8")
    monkeypatch.setattr(db, "MIGRATIONS_DIR", migrations)

    conn = sqlite3.connect(tmp_path / "atomic.db")
    try:
        with pytest.raises(sqlite3.OperationalError):
            db.migrate(conn)
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        applied = conn.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0]
    finally:
        conn.close()

    assert "alpha" not in tables
    assert applied == 0


def test_migration_recovers_a_partially_applied_install(tmp_path):
    target = tmp_path / "partial.db"
    conn = db.connect(target)
    conn.close()

    raw = sqlite3.connect(target)
    try:
        raw.execute("DELETE FROM schema_migrations WHERE version IN (2, 7)")
        raw.commit()
        db.migrate(raw)
        versions = [row[0] for row in raw.execute(
            "SELECT version FROM schema_migrations ORDER BY version")]
        columns = [row[1] for row in raw.execute("PRAGMA table_info(jobs)")]
        tables = {row[0] for row in raw.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        raw.close()

    assert versions == [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15]
    assert columns.count("column_map_json") == 1
    assert columns.count("activate_now") == 1
    assert "header_profile" in tables and "owned_decks" in tables


def test_concurrent_migrations_serialize_on_one_database(tmp_path):
    target = tmp_path / "concurrent.db"
    barrier = threading.Barrier(2)
    errors: list[Exception] = []

    def run() -> None:
        conn = sqlite3.connect(target, timeout=30)
        conn.execute("PRAGMA busy_timeout=30000")
        try:
            barrier.wait(timeout=10)
            db.migrate(conn)
        except Exception as exc:  # noqa: BLE001 - reported by the test below
            errors.append(exc)
        finally:
            conn.close()

    threads = [threading.Thread(target=run) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    check = sqlite3.connect(target)
    try:
        versions = [row[0] for row in check.execute(
            "SELECT version FROM schema_migrations ORDER BY version")]
    finally:
        check.close()

    assert errors == []
    assert versions == [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15]


def test_statements_handles_multiple_per_line_and_inline_comments():
    sql = (
        "CREATE TABLE a (x TEXT DEFAULT 'a;b'); -- comment; with; semicolons\n"
        "ALTER TABLE a ADD COLUMN y TEXT; /* block ; comment */ "
        "CREATE TABLE z (q INTEGER);\n"
    )
    statements = db._statements(sql)
    assert len(statements) == 3
    assert statements[0] == "CREATE TABLE a (x TEXT DEFAULT 'a;b');"
    assert statements[1] == "ALTER TABLE a ADD COLUMN y TEXT;"
    assert statements[2] == "CREATE TABLE z (q INTEGER);"


def test_migrate_applies_foreign_keys_pragma_on_raw_connections(tmp_path):
    conn = sqlite3.connect(tmp_path / "raw.db")
    try:
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 0
        db.migrate(conn)
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    finally:
        conn.close()
