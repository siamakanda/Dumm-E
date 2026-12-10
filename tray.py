"""Windows system-tray presence for the worker.

The tray process owns the session lock and keeps the scheduler eligible to run. Its menu can
open the control panel (which takes over the lock) or quit the app entirely. It deliberately
does no portal work itself: "Run Due" launches the normal worker, which honours the same lock.
"""
from __future__ import annotations

import datetime as dt
import os
import subprocess
import sys
import threading
from pathlib import Path

import assignments
import config
import session_lock


def _python_console() -> str:
    """python.exe for a visible console, falling back to the current interpreter."""
    candidate = Path(sys.executable).with_name("python.exe")
    return str(candidate if candidate.exists() else sys.executable)


def _python_windowless() -> str:
    """pythonw.exe when available, so background work does not flash a console."""
    candidate = Path(sys.executable).with_name("pythonw.exe")
    return str(candidate if candidate.exists() else sys.executable)


def _log(message: str) -> None:
    folder = Path(config.ROOT) / "logs"
    folder.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with (folder / "tray.log").open("a", encoding="utf-8") as handle:
        handle.write(f"{stamp}  {message}\n")


def _title() -> str:
    try:
        rows = assignments.list_all()
    except Exception:  # noqa: BLE001 - a tooltip must never kill the tray
        return "Dumm-E CLI"
    pending = sum(1 for row in rows if row["status"] in (assignments.PENDING,
                                                          assignments.RUNNING))
    failed = sum(1 for row in rows if row["status"] == assignments.FAILED)
    parts = []
    if pending:
        parts.append(f"{pending} pending")
    if failed:
        parts.append(f"{failed} failed")
    return "Dumm-E CLI" + (f" - {', '.join(parts)}" if parts else "")


def _spawn_worker() -> None:
    folder = Path(config.ROOT) / "logs"
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "scheduler.log").open("a", encoding="utf-8") as handle:
        subprocess.Popen(
            [_python_windowless(), str(Path(config.ROOT) / "dumm_e.py"), "--run-scheduled"],
            cwd=str(config.ROOT), stdin=subprocess.DEVNULL, stdout=handle, stderr=handle,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )


def run() -> int:
    """Start the tray; blocks until Open Control Panel or Quit is chosen."""
    if os.name != "nt":
        _log("tray requested on a non-Windows host - ignored")
        return 2
    try:
        import pystray
        from PIL import Image, ImageDraw
    except ImportError as exc:
        _log(f"tray dependencies are missing: {exc}")
        return 2

    lock = session_lock.SessionLock(config.SESSION_LOCK)
    if not lock.acquire():
        _log("another Dumm-E panel or tray is already alive")
        return 2

    state = {"open": False}

    def open_panel(icon, _item):
        state["open"] = True
        icon.stop()

    def run_now(_icon, _item):
        threading.Thread(target=_spawn_worker, daemon=True).start()

    def quit_app(icon, _item):
        icon.stop()

    image = Image.new("RGB", (64, 64), (17, 24, 39))
    draw = ImageDraw.Draw(image)
    draw.rectangle((12, 12, 52, 52), fill=(34, 197, 94))
    draw.text((26, 22), "D", fill=(17, 24, 39))

    icon = pystray.Icon(
        "dumm-e",
        image,
        "Dumm-E CLI",
        pystray.Menu(
            pystray.MenuItem("Open Control Panel", open_panel, default=True),
            pystray.MenuItem("Run Due Assignments", run_now),
            pystray.MenuItem("Quit Dumm-E", quit_app),
        ),
    )
    stop = threading.Event()

    def refresh_title():
        while not stop.wait(30):
            try:
                icon.title = _title()
            except Exception:  # noqa: BLE001 - cosmetic only
                pass

    threading.Thread(target=refresh_title, daemon=True).start()
    try:
        icon.run()
    except Exception as exc:  # noqa: BLE001 - log, never die silently in pythonw
        _log(f"tray failed: {exc}")
        return 1
    finally:
        stop.set()
        lock.release()

    if state["open"]:
        subprocess.Popen(
            [_python_console(), str(Path(config.ROOT) / "dumm_e.py"), "--menu"],
            cwd=str(config.ROOT),
            creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
        )
    else:
        _log("tray quit - worker will stop on the next scheduled run")
    return 0
