"""The job state machine and its repository."""
import json
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import jobs


@pytest.fixture
def conn():
    connection = jobs.db.connect()
    try:
        yield connection
    finally:
        connection.close()


def test_create_job_starts_received_with_an_audit_row(conn):
    job_id = jobs.create_job(conn=conn)

    job = jobs.get_job(job_id, conn=conn)
    events = jobs.events_for(job_id, conn=conn)

    assert job["status"] == "received"
    assert events[0]["action"] == "created"
    assert events[0]["to_status"] == "received"


@pytest.mark.parametrize("current,nxt", [
    ("received", "needs_input"), ("received", "ready_for_review"),
    ("needs_input", "received"), ("ready_for_review", "received"),
    ("ready_for_review", "approved"), ("approved", "uploaded"),
    ("uploaded", "scheduled"),
    ("scheduled", "active"), ("active", "rolled_back"),
    ("failed", "received"), ("failed", "approved"), ("failed", "uploaded"),
])
def test_allowed_transitions_move_the_job(conn, current, nxt):
    job_id = jobs.create_job(status=current, conn=conn)

    updated = jobs.transition(job_id, nxt, action="test", actor="alice", conn=conn)

    assert updated["status"] == nxt
    assert updated["updated_at"]


@pytest.mark.parametrize("current,nxt", [
    ("received", "approved"), ("received", "active"), ("rolled_back", "received"),
    ("uploaded", "active"), ("active", "scheduled"),
])
def test_disallowed_transitions_raise_and_change_nothing(conn, current, nxt):
    job_id = jobs.create_job(status=current, conn=conn)
    before = jobs.events_for(job_id, conn=conn)

    with pytest.raises(jobs.JobTransitionError):
        jobs.transition(job_id, nxt, action="bad", conn=conn)

    assert jobs.get_job(job_id, conn=conn)["status"] == current
    assert len(jobs.events_for(job_id, conn=conn)) == len(before)


def test_each_transition_writes_an_audit_row(conn):
    job_id = jobs.create_job(conn=conn)

    jobs.transition(job_id, "ready_for_review", action="converted", actor="system",
                    details={"rows": 5}, conn=conn)

    event = jobs.events_for(job_id, conn=conn)[-1]
    assert (event["from_status"], event["to_status"]) == ("received", "ready_for_review")
    assert event["action"] == "converted"
    assert event["actor"] == "system"
    assert json.loads(event["details_json"]) == {"rows": 5}


def test_failure_records_the_reason_and_leaving_failed_clears_it(conn):
    job_id = jobs.create_job(status="approved", conn=conn)

    failed = jobs.transition(job_id, "failed", action="upload", failure_reason="boom",
                             conn=conn)
    assert failed["failure_reason"] == "boom"

    retried = jobs.transition(job_id, "approved", action="retry", conn=conn)
    assert retried["failure_reason"] is None


def test_unknown_status_and_missing_job_raise(conn):
    job_id = jobs.create_job(conn=conn)

    with pytest.raises(jobs.JobTransitionError):
        jobs.transition(job_id, "nonsense", action="x", conn=conn)
    with pytest.raises(LookupError):
        jobs.transition(9999, "ready_for_review", action="x", conn=conn)


def test_files_and_listing(conn):
    job_id = jobs.create_job(conn=conn)
    jobs.add_file(job_id, role="original", path="/x/a.csv", sha256="abc", size_bytes=10,
                  original_name="a.csv", conn=conn)

    files = jobs.list_files(job_id, conn=conn)
    assert files[0]["sha256"] == "abc"
    assert files[0]["original_name"] == "a.csv"
    assert [job["id"] for job in jobs.list_jobs(conn=conn)] == [job_id]
