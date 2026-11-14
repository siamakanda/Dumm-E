"""Cross-process portal write lock (offline; no switch access)."""
import pathlib
import sys
import threading
import time

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

from filelock import PortalBusy, portal_write_lock


def test_lock_is_reentrant_within_a_thread(tmp_path):
    path = tmp_path / "write.lock"
    with portal_write_lock(path=path, timeout=1):
        with portal_write_lock(path=path, timeout=1):
            pass
    assert True


def test_second_holder_times_out(tmp_path):
    path = tmp_path / "write.lock"
    held = threading.Event()
    release = threading.Event()
    outcome = {}

    def holder():
        with portal_write_lock(path=path, timeout=5):
            held.set()
            release.wait(5)

    def contender():
        held.wait(5)
        try:
            with portal_write_lock(path=path, timeout=0.2):
                outcome["acquired"] = True
        except PortalBusy as exc:
            outcome["error"] = str(exc)

    first = threading.Thread(target=holder)
    second = threading.Thread(target=contender)
    first.start()
    second.start()
    second.join(10)
    release.set()
    first.join(10)

    assert outcome.get("acquired") is None
    assert "another Dummy process" in outcome["error"]


def test_lock_is_released_after_an_error(tmp_path):
    path = tmp_path / "write.lock"
    with pytest.raises(ValueError):
        with portal_write_lock(path=path, timeout=1):
            raise ValueError("boom")

    started = time.time()
    with portal_write_lock(path=path, timeout=1):
        pass
    assert time.time() - started < 1
