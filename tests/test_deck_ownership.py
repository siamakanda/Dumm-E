"""Durable DB ledger of Dumm-E-created switch decks."""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import config
import deck_ownership
import jobs
import operations


def test_record_is_owned_list_and_forget_persist_across_connections():
    assert deck_ownership.record(501, name="Deck", source="dashboard") is True
    assert deck_ownership.is_owned(501) is True
    assert deck_ownership.is_owned("501") is True
    assert deck_ownership.is_owned(999) is False
    rows = deck_ownership.list_owned()
    assert rows == [{"deck_id": 501, "name": "Deck", "job_id": None,
                     "source": "dashboard", "created_at": rows[0]["created_at"]}]
    assert rows[0]["created_at"].endswith("Z")

    assert deck_ownership.forget(501) is True
    assert deck_ownership.is_owned(501) is False
    assert deck_ownership.forget(501) is False


def test_record_links_job_and_rejects_invalid_ids():
    job_id = jobs.create_job()
    assert deck_ownership.record(600, name="J", job_id=job_id, source="dashboard")
    rows = {row["deck_id"]: row for row in deck_ownership.list_owned()}
    assert rows[600]["job_id"] == job_id
    assert deck_ownership.record("nope") is False
    assert deck_ownership.is_owned(None) is False
    assert deck_ownership.forget("nope") is False


def test_backfill_seeds_existing_operations_records():
    operations.record("create_deck", "A", status="done", response={"id": 801})
    operations.record("create_deck", "B", status="pending", response={"id": 802})
    operations.record("create_deck", "C", status="done", response={"id": "803"})

    assert deck_ownership.backfill_from_operations() == 2
    assert sorted(row["deck_id"] for row in deck_ownership.list_owned()) == [801, 803]
    assert deck_ownership.backfill_from_operations() == 0


def test_operations_log_fallback_backfills_the_db_ledger():
    operations.record("create_deck", "Old Deck", status="done", response={"id": 700})

    assert deck_ownership.is_owned(700) is True

    # Removing the intent log afterwards must not lose ownership: it was backfilled in SQLite.
    pathlib.Path(config.OPERATIONS_LOG).unlink()
    assert operations.owns_deck(700) is False
    assert deck_ownership.is_owned(700) is True
    assert any(row["deck_id"] == 700 for row in deck_ownership.list_owned())


def test_name_for_returns_recorded_deck_name_or_none():
    assert deck_ownership.record(640, name="Active Deck Alpha", source="dashboard")
    assert deck_ownership.name_for(640) == "Active Deck Alpha"
    assert deck_ownership.name_for("640") == "Active Deck Alpha"
    assert deck_ownership.name_for(9999) is None
    assert deck_ownership.name_for("bad") is None
    assert deck_ownership.name_for(None) is None
    deck_ownership.forget(640)
