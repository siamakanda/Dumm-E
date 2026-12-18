"""The dashboard database layer: migrations, pragmas, and coexistence with assignments.py."""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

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
    finally:
        conn.close()

    assert {"settings", "carriers", "trunks", "jobs", "job_files", "job_events",
            "commands", "job_diff_summary", "job_diff_rows",
            "job_validation_findings", "trunk_alias", "header_profile",
            "global_column_alias", "owned_decks"} <= tables
    assert {"column_map_json", "transforms_json", "effective_date_source",
            "activate_now"} <= job_columns
    assert {"reviewed_at", "reviewed_by"} <= profile_columns
    assert {"reviewed_at", "reviewed_by"} <= alias_columns
    assert versions == [1, 2, 3, 4, 5, 6, 7, 8]


def test_migrations_are_idempotent_on_reconnect(tmp_path):
    target = tmp_path / "dashboard.db"
    first = db.connect(target)
    first.close()

    second = db.connect(target)
    try:
        versions = second.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0]
    finally:
        second.close()

    assert versions == 8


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
