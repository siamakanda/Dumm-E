"""A cross-process "is Dumm-E alive?" lock.

The TUI and the Windows tray daemon each hold this lock for their whole lifetime. The scheduled
worker checks it before doing anything, so a Task Scheduler run is a no-op when no UI/tray is
alive. The OS releases the lock automatically if the process crashes.
"""
from __future__ import annotations

import os
from pathlib import Path


class SessionLock:
    """An exclusive lock on one file; acquired for the lifetime of a UI/tray process."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._handle = None

    def acquire(self) -> bool:
        """Take the lock without blocking; false when another process already owns it."""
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
            try:
                handle.close()
            except (OSError, UnboundLocalError):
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


def is_held(path: str | Path) -> bool:
    """True when some TUI/tray process currently owns the session lock."""
    probe = SessionLock(path)
    if probe.acquire():
        probe.release()
        return False
    return True


def required() -> bool:
    """True where the scheduled worker is tied to the interactive session (Windows).

    On a headless Linux host the systemd timer is the unattended worker and there is no
    TUI/tray to hold the lock, so the gate must not skip every run.
    """
    return os.name == "nt"
