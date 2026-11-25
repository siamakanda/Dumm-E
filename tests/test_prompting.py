"""Prompting: the difference between "no answer yet" and "nobody to ask"."""
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

from domain import MissingInput
from prompting import ask_required, make_ask


class _Stdin:
    def __init__(self, tty):
        self._tty = tty

    def isatty(self):
        return self._tty


def test_answer_is_trimmed(monkeypatch):
    monkeypatch.setattr(sys, "stdin", _Stdin(tty=True))
    monkeypatch.setattr("builtins.input", lambda _prompt="": "  12/6  ")

    assert make_ask()("billing cycle") == "12/6"


def test_non_interactive_stdin_is_a_missing_input(monkeypatch):
    monkeypatch.setattr(sys, "stdin", _Stdin(tty=False))

    with pytest.raises(MissingInput, match="not interactive"):
        make_ask()("effective date")


def test_eof_is_a_missing_input_not_a_crash(monkeypatch):
    monkeypatch.setattr(sys, "stdin", _Stdin(tty=True))
    monkeypatch.setattr("builtins.input", lambda _prompt="": (_ for _ in ()).throw(EOFError()))

    with pytest.raises(MissingInput, match="no input available"):
        make_ask()("effective date")


def test_missing_input_names_the_flag_that_would_avoid_the_prompt(monkeypatch):
    monkeypatch.setattr(sys, "stdin", _Stdin(tty=False))

    with pytest.raises(MissingInput) as caught:
        make_ask()("trunk number")

    assert "trunk number" in str(caught.value)


def test_ask_required_without_a_prompt_function_raises():
    with pytest.raises(MissingInput, match="pass the matching flag"):
        ask_required(None, "billing cycle")


def test_ask_required_delegates():
    asked = []

    def ask(question):
        asked.append(question)
        return "y"

    assert ask_required(ask, "merge?") == "y"
    assert asked == ["merge?"]
