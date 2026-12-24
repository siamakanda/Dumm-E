"""The SQLite assignment queue: scheduling, due selection and atomic claims."""
import pathlib
import sqlite3
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import assignments


def _job(**overrides):
    base = dict(deck_id=412, deck_name="BTCL TNT 12/01/2026", trunk_id=87,
                trunk_name="BTCL TNT TRUNK", run_at="2026-12-01T00:00:00Z")
    base.update(overrides)
    return base


@pytest.fixture
def conn(tmp_path):
    connection = assignments.connect(tmp_path / "q.db")
    try:
        yield connection
    finally:
        connection.close()


def test_schedule_then_read_back(conn):
    job_id = assignments.schedule(**_job(), conn=conn)

    row = assignments.get(job_id, conn=conn)

    assert row["deck_id"] == 412
    assert row["trunk_id"] == 87
    assert row["status"] == assignments.PENDING
    assert row["attempts"] == 0


def test_scheduling_the_same_job_twice_keeps_one_row(conn):
    first = assignments.schedule(**_job(), conn=conn)
    second = assignments.schedule(**_job(), conn=conn)

    count = conn.execute("SELECT COUNT(*) FROM assignments").fetchone()[0]

    assert first == second
    assert count == 1


def test_due_returns_only_pending_jobs_at_or_before_now(conn):
    early = assignments.schedule(**_job(deck_id=1, run_at="2026-12-01T00:00:00Z"), conn=conn)
    same = assignments.schedule(**_job(deck_id=2, run_at="2026-12-02T00:00:00Z"), conn=conn)
    assignments.schedule(**_job(deck_id=3, run_at="2026-12-03T00:00:00Z"), conn=conn)

    rows = assignments.due("2026-12-02T00:00:00Z", conn=conn)

    assert [r["id"] for r in rows] == [early, same]


def test_schedule_can_refuse_an_active_duplicate_atomically(conn):
    assignments.schedule(**_job(run_at="2026-12-01T00:00:00Z"), conn=conn)

    with pytest.raises(ValueError, match="already queued"):
        assignments.schedule(**_job(run_at="2026-12-02T00:00:00Z"),
                             conn=conn, check_active=True)


def test_claim_is_a_single_winner(conn):
    job_id = assignments.schedule(**_job(), conn=conn)

    assert assignments.claim(job_id, "2026-12-02T00:00:00Z", conn=conn) is True
    assert assignments.claim(job_id, "2026-12-02T00:00:00Z", conn=conn) is False

    row = assignments.get(job_id, conn=conn)

    assert row["status"] == assignments.RUNNING
    assert row["attempts"] == 1


def test_claim_refuses_a_second_job_for_the_same_trunk(conn):
    """Two workers must not PATCH the same trunk concurrently."""
    first = assignments.schedule(**_job(deck_id=1), conn=conn)
    second = assignments.schedule(**_job(deck_id=2), conn=conn)

    assert assignments.claim(first, "2026-12-02T00:00:00Z", conn=conn,
                             trunk_id=87) is True
    assert assignments.claim(second, "2026-12-02T00:00:00Z", conn=conn,
                             trunk_id=87) is False
    assert assignments.get(second, conn=conn)["status"] == assignments.PENDING


def test_claim_allows_a_different_trunk(conn):
    first = assignments.schedule(**_job(deck_id=1), conn=conn)
    second = assignments.schedule(**_job(deck_id=2, trunk_id=88), conn=conn)

    assert assignments.claim(first, "2026-12-02T00:00:00Z", conn=conn,
                             trunk_id=87) is True
    assert assignments.claim(second, "2026-12-02T00:00:00Z", conn=conn,
                             trunk_id=88) is True


def test_set_previous_deck_refuses_a_stale_attempt(conn):
    job_id = assignments.schedule(**_job(), conn=conn)
    assignments.claim(job_id, "2026-12-02T00:00:00Z", conn=conn, trunk_id=87)

    assert assignments.set_previous_deck(job_id, 100, conn=conn, attempts=1) is True
    assert assignments.set_previous_deck(job_id, 200, conn=conn, attempts=2) is False
    assert assignments.get(job_id, conn=conn)["previous_deck_id"] == 100


def test_mark_rolled_back_only_stamps_once(conn):
    job_id = assignments.schedule(**_job(), conn=conn)

    assert assignments.mark_rolled_back(job_id, conn=conn,
                                        now="2026-12-02T00:00:00Z") is True
    assert assignments.mark_rolled_back(job_id, conn=conn,
                                        now="2026-12-02T00:01:00Z") is False


def test_still_claimed_matches_the_attempt(conn):
    job_id = assignments.schedule(**_job(), conn=conn)
    assignments.claim(job_id, "2026-12-02T00:00:00Z", conn=conn, trunk_id=87)

    assert assignments.still_claimed(job_id, 1, conn=conn) is True
    assert assignments.still_claimed(job_id, 2, conn=conn) is False


def test_finish_refuses_a_stale_attempt(conn):
    """A slow worker must not overwrite a job another worker reclaimed and claimed."""
    job_id = assignments.schedule(**_job(), conn=conn)
    assert assignments.claim(job_id, "2026-12-02T00:00:00Z", conn=conn,
                             trunk_id=87) is True
    conn.execute("UPDATE assignments SET status=? WHERE id=?", (assignments.PENDING, job_id))
    conn.commit()
    assert assignments.claim(job_id, "2026-12-02T00:01:00Z", conn=conn,
                             trunk_id=87) is True

    assert assignments.finish(job_id, assignments.DONE, conn=conn, attempts=1) is False
    row = assignments.get(job_id, conn=conn)
    assert row["status"] == assignments.RUNNING and row["attempts"] == 2
    assert assignments.finish(job_id, assignments.DONE, conn=conn, attempts=2) is True


def test_finish_records_status_and_error(conn):
    job_id = assignments.schedule(**_job(), conn=conn)
    assignments.claim(job_id, "2026-12-02T00:00:00Z", conn=conn)

    assignments.finish(job_id, assignments.FAILED, error="boom",
                       conn=conn, now="2026-12-02T01:00:00Z")
    row = assignments.get(job_id, conn=conn)

    assert row["status"] == assignments.FAILED
    assert row["last_error"] == "boom"
    assert row["updated_at"] == "2026-12-02T01:00:00Z"


def test_connect_creates_the_parent_directory(tmp_path):
    target = tmp_path / "nested" / "deep" / "q.db"

    connection = assignments.connect(target)
    try:
        connection.execute("SELECT 1")
    finally:
        connection.close()

    assert target.exists()


def test_now_utc_is_iso_utc():
    text = assignments.now_utc()

    assert text.endswith("Z")
    assert len(text) == len("2026-12-01T00:00:00Z")


def test_reclaim_stale_moves_abandoned_running_jobs_to_pending_or_failed(conn):
    retryable = assignments.schedule(**_job(deck_id=1), conn=conn)
    exhausted = assignments.schedule(**_job(deck_id=2), conn=conn)
    fresh = assignments.schedule(**_job(deck_id=3), conn=conn)

    assignments.claim(retryable, "2026-12-02T00:00:00Z", conn=conn)
    for _ in range(3):
        conn.execute("UPDATE assignments SET status='pending' WHERE id=?", (exhausted,))
        assignments.claim(exhausted, "2026-12-02T00:00:00Z", conn=conn)
    assignments.claim(fresh, "2026-12-02T00:50:00Z", conn=conn)

    reclaimed = assignments.reclaim_stale("2026-12-02T01:00:00Z", stale_after_minutes=30, conn=conn)

    assert reclaimed == 2
    assert assignments.get(retryable, conn=conn)["status"] == assignments.PENDING
    assert assignments.get(exhausted, conn=conn)["status"] == assignments.FAILED
    assert assignments.get(fresh, conn=conn)["status"] == assignments.RUNNING


def test_list_all_orders_by_run_at_and_filters_by_status(conn):
    later = assignments.schedule(**_job(deck_id=2, run_at="2026-12-03T00:00:00Z"), conn=conn)
    earlier = assignments.schedule(**_job(deck_id=1, run_at="2026-12-01T00:00:00Z"), conn=conn)
    assignments.finish(later, assignments.FAILED, error="boom", conn=conn)

    assert [r["id"] for r in assignments.list_all(conn=conn)] == [earlier, later]
    assert [r["id"] for r in assignments.list_all(status=assignments.FAILED, conn=conn)] == [later]


def test_cancel_marks_pending_or_failed_job_cancelled_and_skips_done(conn):
    pending_id = assignments.schedule(**_job(deck_id=1), conn=conn)
    failed_id = assignments.schedule(**_job(deck_id=2), conn=conn)
    done_id = assignments.schedule(**_job(deck_id=3), conn=conn)
    assignments.claim(failed_id, "2026-12-01T00:00:00Z", conn=conn)
    assignments.finish(failed_id, assignments.FAILED, error="boom", conn=conn)
    assignments.finish(done_id, assignments.DONE, conn=conn)

    assert assignments.cancel(pending_id, conn=conn) is True
    assert assignments.get(pending_id, conn=conn)["status"] == assignments.CANCELLED
    assert assignments.cancel(failed_id, conn=conn) is True
    assert assignments.get(failed_id, conn=conn)["status"] == assignments.CANCELLED
    assert assignments.cancel(pending_id, conn=conn) is False
    assert assignments.cancel(done_id, conn=conn) is False
    assert assignments.cancel(99999, conn=conn) is False


def test_cancel_refuses_a_running_job(conn):
    """A worker may already be PATCHing; marking it cancelled would be a lie."""
    job_id = assignments.schedule(**_job(), conn=conn)
    assignments.claim(job_id, "2026-12-01T00:00:00Z", conn=conn)

    assert assignments.cancel(job_id, conn=conn) is False
    assert assignments.get(job_id, conn=conn)["status"] == assignments.RUNNING


def test_rescheduling_failed_or_cancelled_job_resets_it_to_pending(conn):
    job_id = assignments.schedule(**_job(previous_deck_id=100), conn=conn)
    assignments.claim(job_id, "2026-12-01T00:00:00Z", conn=conn)
    assignments.finish(job_id, assignments.FAILED, error="boom", conn=conn)

    retried_id = assignments.schedule(**_job(previous_deck_id=200), conn=conn)
    row = assignments.get(retried_id, conn=conn)

    assert retried_id == job_id
    assert row["status"] == assignments.PENDING
    assert row["attempts"] == 0
    assert row["last_error"] is None
    assert row["previous_deck_id"] == 200


# --- list / cancel / reschedule ----------------------------------------------

def test_list_all_orders_by_run_time(conn):
    late = assignments.schedule(**_job(deck_id=2, run_at="2026-12-03T00:00:00Z"), conn=conn)
    early = assignments.schedule(**_job(deck_id=1, run_at="2026-12-01T00:00:00Z"), conn=conn)

    assert [row["id"] for row in assignments.list_all(conn=conn)] == [early, late]


def test_cancel_stops_a_pending_job(conn):
    job_id = assignments.schedule(**_job(), conn=conn)

    assert assignments.cancel(job_id, conn=conn) is True
    assert assignments.get(job_id, conn=conn)["status"] == assignments.CANCELLED
    assert assignments.cancel(job_id, conn=conn) is False       # already cancelled


def test_cancel_refuses_a_finished_job(conn):
    job_id = assignments.schedule(**_job(), conn=conn)
    assignments.finish(job_id, assignments.DONE, conn=conn)

    assert assignments.cancel(job_id, conn=conn) is False
    assert assignments.get(job_id, conn=conn)["status"] == assignments.DONE


def test_cancel_clears_a_pending_retry(conn):
    """A cancelled job must not keep the retry stamp from its last failed attempt."""
    job_id = assignments.schedule(**_job(), conn=conn)
    assignments.claim(job_id, "2026-12-02T00:00:00Z", conn=conn)
    assignments.finish(job_id, assignments.PENDING, error="boom",
                       next_attempt_at="2026-12-03T00:00:00Z", conn=conn)

    assert assignments.cancel(job_id, conn=conn) is True
    assert assignments.get(job_id, conn=conn)["next_attempt_at"] is None


def test_rescheduling_a_failed_job_resets_it(conn):
    job_id = assignments.schedule(**_job(), conn=conn)
    assignments.claim(job_id, "2026-12-02T00:00:00Z", conn=conn)
    assignments.finish(job_id, assignments.FAILED, error="boom", conn=conn)

    again = assignments.schedule(**_job(), conn=conn)

    row = assignments.get(job_id, conn=conn)
    assert again == job_id
    assert row["status"] == assignments.PENDING
    assert row["attempts"] == 0
    assert row["last_error"] is None


def test_rescheduling_a_done_job_keeps_it_done(conn):
    job_id = assignments.schedule(**_job(), conn=conn)
    assignments.finish(job_id, assignments.DONE, conn=conn)

    assignments.schedule(**_job(), conn=conn)

    assert assignments.get(job_id, conn=conn)["status"] == assignments.DONE


# --- retry / migration -------------------------------------------------------

def test_add_minutes_keeps_the_iso_format():
    assert assignments.add_minutes("2026-12-02T00:00:00Z", 90) == "2026-12-02T01:30:00Z"


def test_due_honours_the_retry_time(conn):
    job_id = assignments.schedule(**_job(run_at="2026-12-01T00:00:00Z"), conn=conn)
    assignments.claim(job_id, "2026-12-02T00:00:00Z", conn=conn)
    assignments.finish(job_id, assignments.PENDING, conn=conn,
                       next_attempt_at="2026-12-02T02:00:00Z")

    assert assignments.due("2026-12-02T01:00:00Z", conn=conn) == []
    assert [r["id"] for r in assignments.due("2026-12-02T02:00:00Z", conn=conn)] == [job_id]


def test_connect_migrates_an_old_schema(tmp_path):
    import sqlite3

    target = tmp_path / "old.db"
    raw = sqlite3.connect(target)
    raw.execute(
        "CREATE TABLE assignments (id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " deck_id INTEGER NOT NULL, deck_name TEXT, trunk_id INTEGER NOT NULL,"
        " trunk_name TEXT, run_at TEXT NOT NULL, previous_deck_id INTEGER,"
        " status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,"
        " last_error TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,"
        " UNIQUE(deck_id, trunk_id, run_at))"
    )
    raw.commit()
    raw.close()

    connection = assignments.connect(target)
    try:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(assignments)")}
        versions = [row[0] for row in connection.execute(
            "SELECT version FROM schema_migrations ORDER BY version")]
    finally:
        connection.close()

    assert "next_attempt_at" in columns
    assert "previous_captured" in columns
    assert "rolled_back_at" in columns
    assert "job_id" in columns
    assert versions == list(range(1, 17))


# --- connect() must not rerun migrations once the database is current -----------
#
# connect() runs on every queue read, including every control-panel repaint. Migration
# statements run only on the first connection per database file in this process.

class _RecordingConnection:
    """Forwards to a real connection, recording every statement it executes."""

    def __init__(self, conn, log):
        self._conn = conn
        self._log = log

    def execute(self, sql, *rest):
        self._log.append(str(sql))
        return self._conn.execute(sql, *rest)

    def executescript(self, sql):
        self._log.append(str(sql))
        return self._conn.executescript(sql)

    def __getattr__(self, name):
        return getattr(self._conn, name)


def test_connect_does_not_rerun_migrations_when_current(tmp_path, monkeypatch):
    target = tmp_path / "queue.db"
    first = assignments.connect(target)
    try:
        versions = first.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0]
    finally:
        first.close()
    assert versions == 16

    log = []
    real_connect = sqlite3.connect

    monkeypatch.setattr(sqlite3, "connect",
                        lambda *a, **k: _RecordingConnection(real_connect(*a, **k), log))
    second = assignments.connect(target)
    try:
        migrations = [s for s in log if "schema_migrations" in s or "ALTER TABLE" in s]
        assert migrations == [], f"connect() reran migrations: {migrations}"
    finally:
        second.close()


def test_an_old_schema_is_still_upgraded(tmp_path):
    """The early return must not skip a database that is genuinely behind."""
    target = tmp_path / "old.db"
    raw = sqlite3.connect(target)
    raw.execute(
        "CREATE TABLE assignments (id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " deck_id INTEGER NOT NULL, deck_name TEXT, trunk_id INTEGER NOT NULL,"
        " trunk_name TEXT, run_at TEXT NOT NULL, previous_deck_id INTEGER,"
        " status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,"
        " last_error TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,"
        " UNIQUE(deck_id, trunk_id, run_at))"
    )
    raw.execute("PRAGMA user_version = 1")
    raw.commit()
    raw.close()

    conn = assignments.connect(target)
    try:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(assignments)")}
        versions = [row[0] for row in conn.execute(
            "SELECT version FROM schema_migrations ORDER BY version")]
    finally:
        conn.close()

    assert {"previous_captured", "rolled_back_at"} <= columns
    assert versions == list(range(1, 17))


# --- moving a queued job to a new time ------------------------------------

def _pending():
    return assignments.schedule(deck_id=412, deck_name="D", trunk_id=87, trunk_name="T",
                                run_at="2026-12-01T00:00:00Z")


def test_reschedule_moves_a_pending_job():
    job_id = _pending()

    assert assignments.reschedule(job_id, "2026-12-05T09:30:00Z") is True
    assert assignments.get(job_id)["run_at"] == "2026-12-05T09:30:00Z"


def test_reschedule_clears_a_pending_retry():
    """A job waiting on a retry stamp must not still wait after being moved."""
    job_id = _pending()
    conn = assignments.connect()
    try:
        assignments.finish(job_id, assignments.PENDING, conn=conn, error="boom",
                           next_attempt_at="2026-12-02T00:00:00Z")
    finally:
        conn.close()

    assignments.reschedule(job_id, "2026-12-05T09:30:00Z")

    assert assignments.get(job_id)["next_attempt_at"] is None


def test_reschedule_refuses_a_completed_job():
    job_id = _pending()
    conn = assignments.connect()
    try:
        assignments.claim(job_id, "2026-12-01T00:00:00Z", conn=conn)
        assignments.finish(job_id, assignments.DONE, conn=conn)
    finally:
        conn.close()

    assert assignments.reschedule(job_id, "2026-12-05T09:30:00Z") is False
    assert assignments.get(job_id)["run_at"] == "2026-12-01T00:00:00Z"


def test_reschedule_refuses_a_running_job(conn):
    """A running worker may already be PATCHing; moving its time would be a lie."""
    job_id = assignments.schedule(**_job(), conn=conn)
    assignments.claim(job_id, "2026-12-01T00:00:00Z", conn=conn, trunk_id=87)

    assert assignments.reschedule(job_id, "2026-12-05T09:30:00Z", conn=conn) is False
    assert assignments.get(job_id, conn=conn)["status"] == assignments.RUNNING


def test_reschedule_refuses_a_missing_job():
    assert assignments.reschedule(9999, "2026-12-05T09:30:00Z") is False


def test_reschedule_collision_is_a_readable_error():
    """UNIQUE(deck_id, trunk_id, run_at) must surface as advice, not a traceback."""
    first = _pending()
    second = assignments.schedule(deck_id=412, deck_name="D", trunk_id=87, trunk_name="T",
                                  run_at="2026-12-05T09:30:00Z")

    with pytest.raises(ValueError, match="already scheduled at that time"):
        assignments.reschedule(second, "2026-12-01T00:00:00Z")   # onto the first job's time
    assert assignments.get(second)["run_at"] == "2026-12-05T09:30:00Z"
    assert assignments.get(first)["run_at"] == "2026-12-01T00:00:00Z"
