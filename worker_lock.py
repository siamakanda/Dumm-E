"""Single-instance lock for the continuous dashboard worker.

Two workers would both claim the same SQLite commands and due assignments, so a second
``--worker`` (an accidental manual start, or a restart overlapping the old process) must refuse
to run. The OS releases the advisory lock automatically if the process dies, so no stale lock
file can ever wedge a restart.
"""
from __future__ import annotations

import os
from pathlib import Path


class WorkerLock:
    """An exclusive advisory lock on one file, held for the lifetime of the worker process."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._handle = None

    def acquire(self) -> bool:
        """Take the lock without blocking; false when another process already owns it."""
        handle = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            handle = self.path.open("a+b")
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            if handle is not None:
                try:
                    handle.close()
                except OSError:
                    pass
            return False
        self._handle = handle
        return True

    def release(self) -> None:
        """Release the lock; safe to call more than once."""
        handle, self._handle = self._handle, None
        if handle is None:
            return
        try:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            handle.close()
