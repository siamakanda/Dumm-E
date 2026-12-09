"""The cold-start check: what a fresh install is missing, said before anything else."""
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import config
import setup_check


def _by_name(checks):
    return {entry.name: entry for entry in checks}


def test_whitespace_only_credentials_are_rejected(monkeypatch):
    monkeypatch.setattr(config, "USERNAME", "   ")
    monkeypatch.setattr(config, "PASSWORD", "secret")

    with pytest.raises(RuntimeError, match="PORTAL_USERNAME"):
        config.require_credentials()


def test_a_configured_install_is_all_ok(monkeypatch):
    monkeypatch.setattr(config, "USERNAME", "someone")
    monkeypatch.setattr(config, "PASSWORD", "secret")

    checks = setup_check.check()

    assert all(entry.level == setup_check.OK for entry in checks)
    assert setup_check.blocking(checks) is False


def test_blank_credentials_block_a_run(monkeypatch):
    monkeypatch.setattr(config, "USERNAME", "")
    monkeypatch.setattr(config, "PASSWORD", "")

    checks = _by_name(setup_check.check())

    assert checks["Portal login"].level == setup_check.FAIL
    assert setup_check.blocking() is True


def test_missing_env_file_is_called_out_specifically(monkeypatch, tmp_path):
    """The very first launch has no .env at all - say that, not 'blank field'."""
    monkeypatch.setattr(config, "USERNAME", "")
    monkeypatch.setattr(config, "PASSWORD", "")
    monkeypatch.setattr(config, "ENV_FILE", tmp_path / "absent.env")

    checks = _by_name(setup_check.check())

    assert "no .env" in checks["Portal login"].detail
    assert ".env.example" in checks["Portal login"].detail


def test_present_but_blank_env_names_the_blank_fields(monkeypatch, tmp_path):
    env = tmp_path / ".env"
    env.write_text("PORTAL_USERNAME=\n", encoding="utf-8")
    monkeypatch.setattr(config, "USERNAME", "")
    monkeypatch.setattr(config, "PASSWORD", "")
    monkeypatch.setattr(config, "ENV_FILE", env)

    checks = _by_name(setup_check.check())

    assert "PORTAL_USERNAME" in checks["Portal login"].detail


def test_whitespace_only_credentials_do_not_count(monkeypatch):
    """A value of spaces looks set and fails at login - treat it as missing."""
    monkeypatch.setattr(config, "USERNAME", "   ")
    monkeypatch.setattr(config, "PASSWORD", "   ")

    assert setup_check.missing_credentials() is True


def test_the_inbox_being_empty_is_not_a_problem(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "USERNAME", "u")
    monkeypatch.setattr(config, "PASSWORD", "p")
    monkeypatch.setattr(config, "INBOX_DIR", tmp_path)

    checks = _by_name(setup_check.check())

    assert checks["Inbox"].level == setup_check.OK
    assert "empty" in checks["Inbox"].detail


def test_the_inbox_counts_waiting_decks(monkeypatch, tmp_path):
    (tmp_path / "rates.csv").write_text("x", encoding="utf-8")
    (tmp_path / "notes.txt").write_text("x", encoding="utf-8")
    monkeypatch.setattr(config, "USERNAME", "u")
    monkeypatch.setattr(config, "PASSWORD", "p")
    monkeypatch.setattr(config, "INBOX_DIR", tmp_path)

    checks = _by_name(setup_check.check())

    assert "1 deck file" in checks["Inbox"].detail


def test_a_missing_inbox_warns_but_does_not_block(monkeypatch, tmp_path):
    """It is created on first use, so a missing folder must not stop the app."""
    monkeypatch.setattr(config, "USERNAME", "u")
    monkeypatch.setattr(config, "PASSWORD", "p")
    monkeypatch.setattr(config, "INBOX_DIR", tmp_path / "not-there")

    checks = _by_name(setup_check.check())

    assert checks["Inbox"].level == setup_check.WARN
    assert setup_check.blocking() is False
