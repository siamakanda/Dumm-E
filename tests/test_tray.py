"""The Windows tray only needs light tests; starting a real icon belongs to manual acceptance."""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import assignments
import tray


def test_the_tray_is_windows_only(monkeypatch):
    monkeypatch.setattr(tray.os, "name", "posix")
    monkeypatch.setattr(tray, "_log", lambda _message: None)

    assert tray.run() == 2


def test_the_tooltip_counts_pending_and_failed(monkeypatch):
    rows = [
        {"status": assignments.PENDING},
        {"status": assignments.RUNNING},
        {"status": assignments.FAILED},
        {"status": assignments.DONE},
    ]
    monkeypatch.setattr(tray.assignments, "list_all", lambda: rows)

    title = tray._title()

    assert "2 pending" in title
    assert "1 failed" in title
