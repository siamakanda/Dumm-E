"""The session lock that gates the scheduled Windows worker."""
import sys
import pathlib

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import session_lock
from session_lock import SessionLock, is_held


def test_a_lock_is_exclusive_and_releases_cleanly(tmp_path):
    path = tmp_path / "session.lock"
    first = SessionLock(path)
    second = SessionLock(path)

    assert first.acquire() is True
    assert is_held(path) is True
    assert second.acquire() is False

    first.release()
    assert is_held(path) is False
    assert second.acquire() is True
    second.release()


def test_is_held_is_false_when_nobody_has_the_lock(tmp_path):
    assert is_held(tmp_path / "missing" / "session.lock") is False


def test_the_lock_is_required_only_on_windows(monkeypatch):
    monkeypatch.setattr(session_lock.os, "name", "nt")
    assert session_lock.required() is True

    monkeypatch.setattr(session_lock.os, "name", "posix")
    assert session_lock.required() is False
