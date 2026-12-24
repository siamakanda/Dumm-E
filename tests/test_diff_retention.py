"""Retention of large per-prefix diff rows while summaries stay permanent."""
import datetime as dt
import pathlib
import re
import sys

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import config
import jobs
from webapp import security
from webapp.app import create_app

PASSWORD_HASH = security.hash_password("s3cret")
TOKEN_RE = re.compile(r'name="csrf_token" value="([^"]+)"')


@pytest.fixture
def conn():
    connection = jobs.db.connect()
    try:
        yield connection
    finally:
        connection.close()


def _save_diff(job_id, rows=3):
    jobs.save_diff(job_id, {
        "active_deck_id": 7,
        "counts": {"prefix_count": rows, "active_prefix_count": rows,
                   "new": 0, "removed": 0, "increase": rows, "decrease": 0},
        "avg_change_pct": {"inter_rate": 1.5}, "billing_terms_changed": 0,
        "computed_at": "2026-12-15T12:00:00Z",
    }, [{"prefix": f"120120{i}", "change": "increase", "old_inter": "0.001",
         "new_inter": "0.002", "pct_inter": "10.0"} for i in range(rows)])


def _future(days=60):
    return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=days)).strftime(
        config.UTC_FORMAT)


def _row_count(conn, job_id):
    return int(conn.execute(
        "SELECT COUNT(*) FROM job_diff_rows WHERE job_id=?", (job_id,)).fetchone()[0])


@pytest.mark.parametrize("status", ["active", "rolled_back"])
def test_finished_task_detail_ages_out_but_summary_survives(conn, status):
    job_id = jobs.create_job(status=status, conn=conn)
    _save_diff(job_id)

    stamp = _future()
    result = jobs.prune_expired_diff_details(now=stamp, conn=conn)

    assert result["jobs"] == 1 and result["rows"] == 3 and result["job_ids"] == [job_id]
    assert _row_count(conn, job_id) == 0
    summary = jobs.get_diff_summary(job_id, conn=conn)
    assert summary["counts"]["increase"] == 3
    assert jobs.get_diff_detail_pruned(job_id, conn=conn) == stamp
    # A second pass is a no-op and does not rewrite the marker.
    again = jobs.prune_expired_diff_details(now=_future(days=61), conn=conn)
    assert again["jobs"] == 0
    assert jobs.get_diff_detail_pruned(job_id, conn=conn) == stamp


@pytest.mark.parametrize("status", ["failed", "ready_for_review", "scheduled", "uploaded"])
def test_unfinished_task_detail_is_never_pruned(conn, status):
    job_id = jobs.create_job(status=status, conn=conn)
    _save_diff(job_id)

    result = jobs.prune_expired_diff_details(now=_future(), conn=conn)

    assert result["jobs"] == 0
    assert _row_count(conn, job_id) == 3
    assert jobs.get_diff_detail_pruned(job_id, conn=conn) is None


def test_recent_finished_task_detail_is_kept(conn):
    job_id = jobs.create_job(status="active", conn=conn)
    _save_diff(job_id)

    result = jobs.prune_expired_diff_details(
        now=(dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=1)).strftime(
            config.UTC_FORMAT), conn=conn)

    assert result["jobs"] == 0
    assert _row_count(conn, job_id) == 3


def test_new_diff_or_clear_removes_the_pruned_marker(conn):
    job_id = jobs.create_job(status="active", conn=conn)
    _save_diff(job_id)
    jobs.prune_expired_diff_details(now=_future(), conn=conn)
    assert jobs.get_diff_detail_pruned(job_id, conn=conn)

    _save_diff(job_id, rows=1)

    assert _row_count(conn, job_id) == 1
    assert jobs.get_diff_detail_pruned(job_id, conn=conn) is None


def test_deleting_a_pruned_job_removes_its_marker(conn):
    job_id = jobs.create_job(status="active", conn=conn)
    _save_diff(job_id)
    jobs.prune_expired_diff_details(now=_future(), conn=conn)

    jobs.delete_job_rows(job_id, conn=conn)

    assert conn.execute("SELECT 1 FROM settings WHERE key=?",
                        (f"diff_detail_pruned:{job_id}",)).fetchone() is None


def test_diff_page_explains_that_detail_aged_out(monkeypatch):
    monkeypatch.setattr(config, "WEB_USERNAME", "admin")
    monkeypatch.setattr(config, "WEB_PASSWORD_HASH", PASSWORD_HASH)
    monkeypatch.setattr(config, "WEB_SECRET_KEY", "test-secret-key")
    monkeypatch.setattr(config, "WEB_COOKIE_SECURE", False)
    monkeypatch.setattr(security, "login_throttle", security.LoginThrottle())
    job_id = jobs.create_job(status="active")
    _save_diff(job_id)
    jobs.prune_expired_diff_details(now=_future())
    client = TestClient(create_app(), follow_redirects=False)
    page = client.get("/login")
    token = TOKEN_RE.search(page.text).group(1)
    login = client.post("/login", data={"username": "admin", "password": "s3cret",
                                       "csrf_token": token})
    assert login.status_code == 303

    page = client.get(f"/jobs/{job_id}/review")

    assert page.status_code == 200
    assert "Detailed per-prefix comparison rows aged out" in page.text
    assert "Diff rows" not in page.text
    assert "Download CSV" not in page.text
    assert "1201200" not in page.text
