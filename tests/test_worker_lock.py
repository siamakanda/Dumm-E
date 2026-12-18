"""The single-instance lock for the continuous dashboard worker."""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

from worker_lock import WorkerLock


def test_acquire_blocks_a_second_holder_until_the_first_releases(tmp_path):
    path = tmp_path / "worker.lock"
    first = WorkerLock(path)
    second = WorkerLock(path)

    assert first.acquire() is True
    assert second.acquire() is False

    first.release()
    assert second.acquire() is True
    assert first.acquire() is False

    second.release()
    assert first.acquire() is True
    first.release()


def test_release_is_idempotent_and_creates_the_parent_directory(tmp_path):
    path = tmp_path / "nested" / "dir" / "worker.lock"
    lock = WorkerLock(path)

    lock.release()          # never acquired: must not raise
    assert lock.acquire() is True
    lock.release()
    lock.release()
    assert path.is_file()
