"""Assignments queue: job linkage and atomic schedule replacement."""
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import assignments


@pytest.fixture
def conn(tmp_path):
    connection = assignments.connect(tmp_path / "q.db")
    try:
        yield connection
    finally:
        connection.close()


def _schedule_job(conn, *, job_id=1, deck_id=412, run_at="2027-06-01T12:30:00Z", replace=False):
    return assignments.schedule_job(
        job_id=job_id, deck_id=deck_id, deck_name="BTCL TNT 02/02/2027",
        trunk_id=87, trunk_name="BTCL TNT TRUNK", run_at=run_at,
        replace=replace, now="2026-12-15T10:00:00Z", conn=conn)


def test_schedule_job_creates_a_linked_pending_row(conn):
    assignment_id, cancelled = _schedule_job(conn)

    row = assignments.get(assignment_id, conn=conn)
    assert row["status"] == assignments.PENDING
    assert row["job_id"] == 1
    assert row["deck_id"] == 412
    assert row["run_at"] == "2027-06-01T12:30:00Z"
    assert cancelled == []


def test_pending_on_trunk_blocks_without_replace(conn):
    first, _ = _schedule_job(conn, job_id=1)

    with pytest.raises(ValueError, match="pending schedule already exists"):
        _schedule_job(conn, job_id=2, deck_id=413)

    rows = assignments.list_all(conn=conn)
    assert len(rows) == 1 and rows[0]["id"] == first


def test_rescheduling_the_same_job_replaces_its_own_pending_row(conn):
    old_id, _ = _schedule_job(conn, job_id=1)

    new_id, cancelled = _schedule_job(
        conn, job_id=1, run_at="2027-06-02T12:30:00Z")

    assert [row["id"] for row in cancelled] == [old_id]
    assert assignments.get(old_id, conn=conn)["status"] == assignments.CANCELLED
    new_row = assignments.get(new_id, conn=conn)
    assert new_row["status"] == assignments.PENDING
    assert new_row["job_id"] == 1 and new_row["run_at"] == "2027-06-02T12:30:00Z"


def test_replace_cancels_the_old_and_creates_the_new(conn):
    old_id, _ = _schedule_job(conn, job_id=1)

    new_id, cancelled = _schedule_job(conn, job_id=2, deck_id=413, replace=True)

    assert [row["id"] for row in cancelled] == [old_id]
    assert assignments.get(old_id, conn=conn)["status"] == assignments.CANCELLED
    new_row = assignments.get(new_id, conn=conn)
    assert new_row["status"] == assignments.PENDING
    assert new_row["job_id"] == 2 and new_row["deck_id"] == 413
    assert [r["id"] for r in assignments.list_all(status=assignments.PENDING, conn=conn)] == [new_id]


def test_a_running_assignment_always_blocks_replacement(conn):
    running_id, _ = _schedule_job(conn, job_id=1, deck_id=413)
    assert assignments.claim(running_id, "2026-12-15T10:00:00Z", conn=conn, trunk_id=87)

    with pytest.raises(ValueError, match="already running"):
        _schedule_job(conn, job_id=2, deck_id=414, replace=True)

    assert assignments.get(running_id, conn=conn)["status"] == assignments.RUNNING


def test_old_database_migrates_the_job_id_column(tmp_path):
    import sqlite3

    target = tmp_path / "old.db"
    raw = sqlite3.connect(target)
    raw.execute(
        "CREATE TABLE assignments (id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " deck_id INTEGER NOT NULL, deck_name TEXT, trunk_id INTEGER NOT NULL,"
        " trunk_name TEXT, run_at TEXT NOT NULL, previous_deck_id INTEGER,"
        " status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,"
        " last_error TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,"
        " UNIQUE(deck_id, trunk_id, run_at))")
    raw.execute("PRAGMA user_version = 2")
    raw.commit()
    raw.close()

    connection = assignments.connect(target)
    try:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(assignments)")}
        applied = connection.execute(
            "SELECT 1 FROM schema_migrations WHERE version=16").fetchone()
    finally:
        connection.close()

    assert "job_id" in columns
    assert applied is not None
