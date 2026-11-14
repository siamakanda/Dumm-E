"""One advisory lock so the CLI, the daemon and the dashboard never write to the switch at once.

The dashboard's ``threading.Lock`` only serialises one process. This uses an OS file lock so a second
process waits (or fails fast) instead of creating a second deck for the same trunk.
"""
from __future__ import annotations

import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import config

_local = threading.local()


class PortalBusy(RuntimeError):
    """Another Dummy process holds the portal write lock."""


def _lock(handle) -> None:
    if os.name == "nt":
        import msvcrt

        if os.fstat(handle.fileno()).st_size == 0:
            handle.write(b"0")          # msvcrt cannot lock a zero-length region
            handle.flush()
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:                                # pragma: no cover - exercised on POSIX deploys
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock(handle) -> None:
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:                            # pragma: no cover
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass


@contextmanager
def portal_write_lock(*, timeout: float = 120.0, path: str | Path | None = None):
    """Exclusive across processes, re-entrant within the current thread."""
    depth = getattr(_local, "depth", 0)
    if depth:                            # already held here - do not deadlock on ourselves
        _local.depth = depth + 1
        try:
            yield
        finally:
            _local.depth -= 1
        return

    lock_path = Path(path or (config.DATA_DIR / ".portal-write.lock"))
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(lock_path, "a+b")
    acquired = False
    deadline = time.time() + max(timeout, 0.0)
    try:
        while True:
            try:
                _lock(handle)
                acquired = True
                break
            except OSError:
                if time.time() >= deadline:
                    raise PortalBusy(
                        "another Dummy process is writing to the switch right now - "
                        "try again when it finishes")
                time.sleep(0.25)
        _local.depth = 1
        yield
    finally:
        if acquired:
            _unlock(handle)
        _local.depth = 0
        handle.close()
