"""Prompting: the difference between "no answer yet" and "nobody to ask"."""
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

from domain import MissingInput, parse_billing_cycle
from dates import require_date
from prompting import (
    _input_with_default,
    _select_with_keys,
    ask_choice,
    ask_confirm,
    ask_prefilled,
    ask_required,
    make_ask,
)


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


# --- ask_choice & interactive selector -------------------------------------

def test_ask_choice_none_raises_missing_input():
    with pytest.raises(MissingInput, match="pass the matching flag"):
        ask_choice(None, "billing cycle", ["12/6", "6/6"])


def test_ask_choice_callable_fallback_selects_preset():
    assert ask_choice(lambda _q: "1", "billing cycle", ["12/6", "6/6"]) == "12/6"
    assert ask_choice(lambda _q: "2", "billing cycle", ["12/6", "6/6"]) == "6/6"


def test_ask_choice_callable_fallback_custom_with_value_and_default():
    replies = iter(["3", "6/1"])
    assert ask_choice(lambda _q: next(replies), "billing cycle", ["12/6", "6/6"],
                      custom_default="12/6") == "6/1"

    replies_default = iter(["3", ""])
    assert ask_choice(lambda _q: next(replies_default), "billing cycle", ["12/6", "6/6"],
                      custom_default="12/6") == "12/6"


def test_ask_choice_callable_fallback_accepts_direct_value():
    assert ask_choice(lambda _q: "6/1", "billing cycle", ["12/6", "6/6"]) == "6/1"


def test_ask_choice_make_ask_non_tty_raises_missing_input(monkeypatch):
    monkeypatch.setattr(sys, "stdin", _Stdin(tty=False))

    with pytest.raises(MissingInput, match="not interactive"):
        ask_choice(make_ask(), "billing cycle", ["12/6", "6/6"])


def test_ask_choice_make_ask_tty_fallback_uses_input(monkeypatch):
    monkeypatch.setattr(sys, "stdin", _Stdin(tty=True))
    monkeypatch.setattr("builtins.input", lambda _prompt="": "2")

    assert ask_choice(make_ask(), "billing cycle", ["12/6", "6/6"]) == "6/6"


def _keys(*sequence):
    it = iter(sequence)
    return lambda: next(it)


def test_select_with_keys_default_enter_picks_first(capsys):
    choice = _select_with_keys("billing cycle", ["12/6", "6/6", "Custom"],
                               read_key=_keys("ENTER"))

    assert choice == "12/6"
    assert "12/6" in capsys.readouterr().out


def test_select_with_keys_arrow_navigation():
    assert _select_with_keys("billing cycle", ["12/6", "6/6", "Custom"],
                             read_key=_keys("DOWN", "ENTER")) == "6/6"
    assert _select_with_keys("billing cycle", ["12/6", "6/6", "Custom"],
                             read_key=_keys("DOWN", "DOWN", "UP", "ENTER")) == "6/6"
    assert _select_with_keys("billing cycle", ["12/6", "6/6", "Custom"],
                             read_key=_keys("UP", "ENTER")) == "12/6"


def test_select_with_keys_number_shortcut():
    assert _select_with_keys("billing cycle", ["12/6", "6/6", "Custom"],
                             read_key=_keys("2")) == "6/6"


def test_select_with_keys_eof_raises_missing_input():
    with pytest.raises(MissingInput, match="no input available"):
        _select_with_keys("billing cycle", ["12/6", "6/6", "Custom"],
                          read_key=_keys("EOF"))


def test_input_with_default_enter_keeps_prefilled_value():
    value = _input_with_default("custom billing cycle", "12/6", read_key=_keys("ENTER"))

    assert value == "12/6"


def test_input_with_default_edits_prefilled_value():
    value = _input_with_default("custom billing cycle", "12/6",
                                read_key=_keys("BACKSPACE", "1", "ENTER"))

    assert value == "12/1"


def test_input_with_default_supports_cursor_movement_and_clear():
    edited = _input_with_default("custom billing cycle", "12/6",
                                 read_key=_keys("LEFT", "LEFT", "BACKSPACE", "6", "ENTER"))
    assert edited == "16/6"

    cleared = _input_with_default("custom billing cycle", "12/6",
                                  read_key=_keys("CTRL_U", "1", "/", "1", "ENTER"))
    assert cleared == "1/1"


def test_input_with_default_empty_falls_back_to_default():
    value = _input_with_default("custom billing cycle", "12/6",
                                read_key=_keys("CTRL_U", "ENTER"))

    assert value == "12/6"


def test_ask_choice_select_custom_via_keys(monkeypatch):
    monkeypatch.setattr(sys, "stdin", _Stdin(tty=True))
    monkeypatch.setattr("prompting._can_read_keys", lambda: True)
    monkeypatch.setattr("prompting._read_key", _keys("DOWN", "DOWN", "ENTER", "BACKSPACE", "1", "ENTER"))

    result = ask_choice(make_ask(), "billing cycle", ["12/6", "6/6"], custom_default="12/6")

    assert result == "12/1"


def test_select_with_keys_ansi_tty_redraws_and_collapses(monkeypatch):
    import io

    class _TtyStream(io.StringIO):
        def isatty(self):
            return True

    stream = _TtyStream()
    monkeypatch.setattr("prompting.console.cursor_ok", lambda: True)

    chosen = _select_with_keys(
        "billing cycle",
        ["12/6", "6/6", "Custom"],
        read_key=_keys("DOWN", "ENTER"),
        stream=stream,
    )

    output = stream.getvalue()
    assert chosen == "6/6"
    assert "\033[?25l" in output
    assert "\033[?25h" in output
    assert "? billing cycle > 6/6" in output


def test_input_with_default_ansi_tty_moves_cursor_left_on_edit(monkeypatch):
    import io

    class _TtyStream(io.StringIO):
        def isatty(self):
            return True

    stream = _TtyStream()
    monkeypatch.setattr("prompting.console.cursor_ok", lambda: True)

    value = _input_with_default(
        "billing cycle (custom)",
        "12/6",
        read_key=_keys("LEFT", "LEFT", "BACKSPACE", "6", "ENTER"),
        stream=stream,
    )

    assert value == "16/6"
    assert "\033[2D" in stream.getvalue()


# --- inline validation ------------------------------------------------------

def test_numbered_choice_reprompts_until_valid(capsys):
    replies = iter(["3", "12x6", "3", "6/1"])

    value = ask_choice(
        lambda _q: next(replies),
        "billing cycle",
        ["12/6", "6/6"],
        custom_default="12/6",
        validate=parse_billing_cycle,
    )

    assert value == "6/1"
    assert "billing cycle must look like" in capsys.readouterr().out


def test_numbered_choice_valid_preset_skips_custom(capsys):
    assert ask_choice(lambda _q: "2", "billing cycle", ["12/6", "6/6"],
                      validate=parse_billing_cycle) == "6/6"


def test_select_with_keys_reprompts_on_invalid_custom(monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", _Stdin(tty=True))
    monkeypatch.setattr("prompting._can_read_keys", lambda: True)
    monkeypatch.setattr(
        "prompting._read_key",
        _keys("DOWN", "DOWN", "ENTER",
              "CTRL_U", "1", "x", "ENTER",
              "CTRL_U", "6", "/", "1", "ENTER"),
    )

    result = ask_choice(
        make_ask(),
        "billing cycle",
        ["12/6", "6/6"],
        custom_default="12/6",
        validate=parse_billing_cycle,
    )

    assert result == "6/1"
    assert "billing cycle must look like" in capsys.readouterr().out


# --- prefilled editor (assignment date) -------------------------------------

class _Editor:
    def __init__(self, values):
        self._values = iter(values)
        self.defaults = []

    def edit(self, _question, default):
        self.defaults.append(default)
        return next(self._values)


def test_ask_prefilled_returns_the_edited_value():
    editor = _Editor(["11/15/2026"])

    value = ask_prefilled(editor, "assignment date", "11/14/2026", validate=require_date)

    assert value == "11/15/2026"
    assert editor.defaults == ["11/14/2026"]


def test_ask_prefilled_reprompts_until_the_date_parses(capsys):
    editor = _Editor(["nope", "11/15/2026"])

    value = ask_prefilled(editor, "assignment date", "11/14/2026", validate=require_date)

    assert value == "11/15/2026"
    assert editor.defaults == ["11/14/2026", "nope"]
    assert "date must look like" in capsys.readouterr().out


def test_ask_prefilled_callable_fallback_keeps_default_on_empty():
    assert ask_prefilled(lambda _q: "", "assignment date", "11/14/2026") == "11/14/2026"


def test_edit_with_keys_accepts_prefilled_value(monkeypatch):
    monkeypatch.setattr(sys, "stdin", _Stdin(tty=True))
    monkeypatch.setattr("prompting._can_read_keys", lambda: True)
    monkeypatch.setattr("prompting._read_key", _keys("BACKSPACE", "5", "ENTER"))

    value = make_ask().edit("assignment date", "11/14/2026")

    assert value == "11/14/2025"


@pytest.mark.parametrize("reply,default,expected", [
    ("y", False, True),
    ("YES", False, True),
    ("n", True, False),
    ("", False, False),
    ("", True, True),
])
def test_ask_confirm_handles_yes_no_and_default(reply, default, expected):
    assert ask_confirm(lambda _q: reply, "proceed?", default=default) is expected


def test_ask_confirm_none_raises_missing_input():
    with pytest.raises(MissingInput, match="pass the matching flag"):
        ask_confirm(None, "proceed?")
