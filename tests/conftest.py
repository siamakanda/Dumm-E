"""Test-wide guards: keep the suite offline and out of the real data/ directory."""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import pytest

import config


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    # Deck responses must never land in the real data/ dir during tests.
    monkeypatch.setattr(config, "DECK_RESPONSES", tmp_path / "deck_responses.jsonl")
    # An empty drop folder, so tests never pick up real inbox files.
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    monkeypatch.setattr(config, "INBOX_DIR", inbox)
    # Converted output follows the temp inbox (inbox/converted).
    converted = inbox / "converted"
    converted.mkdir()
    monkeypatch.setattr(config, "CONVERTED_DIR", converted)
    # Uploaded originals are archived into inbox/processed/.
    processed = inbox / "processed"
    processed.mkdir()
    monkeypatch.setattr(config, "PROCESSED_DIR", processed)
    # The assignment queue and its audit log must never touch the real data/ dir.
    monkeypatch.setattr(config, "ASSIGNMENTS_DB", tmp_path / "dumm_e.db")
    monkeypatch.setattr(config, "ASSIGNMENTS_AUDIT", tmp_path / "assignments.jsonl")
    # UI state and credentials must never touch the real files.
    monkeypatch.setattr(config, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(config, "ENV_FILE", tmp_path / ".env")
