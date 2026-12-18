"""The create-deck intent log, and resuming a deck created by an interrupted run (I5)."""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import operations
import publish


class FakePortal:
    def __init__(self, existing=None):
        self.existing = existing
        self.created = []

    def find_deck_id(self, name):
        return self.existing

    def create_rate_deck(self, *args, **kwargs):
        self.created.append(args)
        raise AssertionError("a resumed create must not create a second deck")


def test_pending_returns_the_last_unfinished_intent():
    operations.record("create_deck", "BTCL TNT 11/14/2026", status="pending")

    assert operations.pending("create_deck", "BTCL TNT 11/14/2026") is not None


def test_a_completed_intent_is_not_pending():
    operations.record("create_deck", "BTCL TNT 11/14/2026", status="pending")
    operations.record("create_deck", "BTCL TNT 11/14/2026", status="done")

    assert operations.pending("create_deck", "BTCL TNT 11/14/2026") is None


def test_intents_are_keyed_by_kind_and_key():
    operations.record("create_deck", "A", status="pending")

    assert operations.pending("create_deck", "B") is None
    assert operations.pending("upload", "A") is None


def test_resume_reuses_a_deck_the_crashed_run_created():
    operations.record("create_deck", "BTCL TNT 11/14/2026", status="pending")
    portal = FakePortal(existing=42)

    result = publish._resume_interrupted_create(portal, "BTCL TNT 11/14/2026")

    assert result == (42, True, False)
    assert portal.created == []
    assert operations.pending("create_deck", "BTCL TNT 11/14/2026") is None   # marked done


def test_resume_does_nothing_without_a_pending_intent():
    portal = FakePortal(existing=42)

    assert publish._resume_interrupted_create(portal, "BTCL TNT 11/14/2026") is None


def test_resume_does_nothing_when_the_switch_has_no_such_deck():
    operations.record("create_deck", "BTCL TNT 11/14/2026", status="pending")
    portal = FakePortal(existing=None)

    assert publish._resume_interrupted_create(portal, "BTCL TNT 11/14/2026") is None


def test_owns_deck_matches_only_done_create_intents_with_that_id():
    operations.record("create_deck", "Pending", status="pending", response={"id": 40})
    operations.record("create_deck", "Done", status="done", response={"id": 42})
    operations.record("create_deck", "Text id", status="done", response={"id": "43"})

    assert operations.owns_deck(42) is True
    assert operations.owns_deck("42") is True
    assert operations.owns_deck(43) is True
    assert operations.owns_deck(40) is False
    assert operations.owns_deck(44) is False
    assert operations.owns_deck("not-an-id") is False


def test_reuse_or_create_skips_the_prompt_on_resume(monkeypatch):
    operations.record("create_deck", "BTCL TNT 11/14/2026", status="pending")
    portal = FakePortal(existing=42)

    def no_prompt(*_args, **_kwargs):
        raise AssertionError("resuming a create must not ask the human to reuse")

    result = publish._reuse_or_create(
        portal, "BTCL TNT 11/14/2026", "", "", ask=no_prompt, file_count=1)

    assert result == (42, True, False)
