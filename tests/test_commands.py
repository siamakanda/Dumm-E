"""The worker command queue."""
import json
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import commands


@pytest.fixture
def conn():
    connection = commands.db.connect()
    try:
        yield connection
    finally:
        connection.close()


def test_enqueue_and_list(conn):
    first = commands.enqueue("sync_trunks", requested_by="alice", conn=conn)
    second = commands.enqueue("rollback", job_id=None, payload={"assignment_id": 3},
                              conn=conn)

    assert [row["id"] for row in commands.list_all(conn=conn)] == [first, second]
    assert commands.get(second, conn=conn)["payload_json"] == json.dumps({"assignment_id": 3})


def test_claim_next_is_oldest_first_and_only_once(conn):
    first = commands.enqueue("sync_trunks", conn=conn)
    second = commands.enqueue("sync_trunks", conn=conn)

    claimed = commands.claim_next("2026-12-15T10:00:00Z", conn=conn)
    again = commands.claim_next("2026-12-15T10:00:00Z", conn=conn)
    nothing = commands.claim_next("2026-12-15T10:00:00Z", conn=conn)

    assert claimed["id"] == first
    assert claimed["status"] == commands.RUNNING
    assert claimed["started_at"] == "2026-12-15T10:00:00Z"
    assert again["id"] == second
    assert nothing is None


def test_finish_records_result_and_rejects_bad_status(conn):
    cmd_id = commands.enqueue("sync_trunks", conn=conn)
    commands.claim_next("2026-12-15T10:00:00Z", conn=conn)

    assert commands.finish(cmd_id, commands.DONE, result={"trunks": 3},
                           conn=conn, now="2026-12-15T10:00:05Z") is True
    row = commands.get(cmd_id, conn=conn)
    assert row["status"] == commands.DONE
    assert row["finished_at"] == "2026-12-15T10:00:05Z"
    assert json.loads(row["result_json"]) == {"trunks": 3}

    with pytest.raises(ValueError):
        commands.finish(cmd_id, "pending", conn=conn)


def test_reclaim_stale_returns_abandoned_commands_to_pending(conn):
    cmd_id = commands.enqueue("sync_trunks", conn=conn)
    commands.claim_next("2026-12-15T09:00:00Z", conn=conn)

    reclaimed = commands.reclaim_stale("2026-12-15T10:00:00Z", stale_after_minutes=30,
                                       conn=conn)

    assert reclaimed == 1
    row = commands.get(cmd_id, conn=conn)
    assert row["status"] == commands.PENDING
    assert row["started_at"] is None
