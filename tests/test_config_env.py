"""Environment parsing helpers: defaults, valid values and named errors."""
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import config


def test_defaults_apply_when_unset(monkeypatch):
    monkeypatch.delenv("DUMME_TEST_INT", raising=False)
    monkeypatch.delenv("DUMME_TEST_FLOAT", raising=False)
    monkeypatch.delenv("DUMME_TEST_BOOL", raising=False)
    monkeypatch.delenv("DUMME_TEST_PATH", raising=False)

    assert config.env_int("DUMME_TEST_INT", 7) == 7
    assert config.env_float("DUMME_TEST_FLOAT", 1.5) == 1.5
    assert config.env_bool("DUMME_TEST_BOOL", True) is True
    assert config.env_path("DUMME_TEST_PATH", "/tmp/x") == pathlib.Path("/tmp/x")


def test_values_are_parsed(monkeypatch):
    monkeypatch.setenv("DUMME_TEST_INT", " 42 ")
    monkeypatch.setenv("DUMME_TEST_FLOAT", "0.25")
    monkeypatch.setenv("DUMME_TEST_PATH", "/tmp/custom.jsonl")
    assert config.env_int("DUMME_TEST_INT", 0) == 42
    assert config.env_float("DUMME_TEST_FLOAT", 0) == 0.25
    assert config.env_path("DUMME_TEST_PATH", "/tmp/x") == pathlib.Path("/tmp/custom.jsonl")


@pytest.mark.parametrize("raw", ["1", "true", "TRUE", " yes ", "on"])
def test_truthy_booleans(monkeypatch, raw):
    monkeypatch.setenv("DUMME_TEST_BOOL", raw)
    assert config.env_bool("DUMME_TEST_BOOL") is True


@pytest.mark.parametrize("raw", ["0", "false", "No", " off "])
def test_falsy_booleans(monkeypatch, raw):
    monkeypatch.setenv("DUMME_TEST_BOOL", raw)
    assert config.env_bool("DUMME_TEST_BOOL", True) is False


def test_malformed_values_name_the_setting(monkeypatch):
    monkeypatch.setenv("DUMME_TEST_INT", "many")
    monkeypatch.setenv("DUMME_TEST_FLOAT", "fast")
    monkeypatch.setenv("DUMME_TEST_BOOL", "sometimes")
    with pytest.raises(ValueError, match="DUMME_TEST_INT"):
        config.env_int("DUMME_TEST_INT", 1)
    with pytest.raises(ValueError, match="DUMME_TEST_FLOAT"):
        config.env_float("DUMME_TEST_FLOAT", 1.0)
    with pytest.raises(ValueError, match="DUMME_TEST_BOOL"):
        config.env_bool("DUMME_TEST_BOOL")
