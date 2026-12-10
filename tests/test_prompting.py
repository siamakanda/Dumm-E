"""Prompting: the difference between "no answer yet" and "nobody to ask"."""
import os
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

from domain import Cancelled, MissingInput, parse_billing_cycle
from dates import require_date
from prompting import (
    _decode_posix_key,
    _input_with_default,
    _read_key_windows,
    _select_many,
    _select_with_keys,
    ask_many,
    ask_choice,
    ask_confirm,
    ask_prefilled,
    ask_required,
    make_ask,
)
from ui import console, visible_len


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


def test_select_with_keys_aligns_notes_in_one_column():
    """The notes are a right-hand column, not part of the label - they all end together."""
    import io

    stream = io.StringIO()
    chosen = _select_with_keys(
        "Options",
        ["Convert & Upload Ratedeck", "Run Due Assignments", "Quit"],
        read_key=_keys("ENTER"),
        stream=stream,
        notes=["inbox: 2", "", "3 decks"],
    )

    assert chosen == "Convert & Upload Ratedeck"
    lines = [line for line in stream.getvalue().splitlines()
             if "inbox:" in line or "3 decks" in line]
    assert len(lines) == 2
    ends = {line.index("inbox:") + len("inbox: 2") if "inbox:" in line
            else line.index("3 decks") + len("3 decks") for line in lines}
    assert len(ends) == 1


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


def test_a_numbered_list_accepts_a_multi_digit_choice():
    """The trunk picker has 56 rows; typing 34 must reach row 34, not row 3."""
    import io

    options = [f"trunk {i:02d}" for i in range(56)]

    chosen = _select_with_keys("pick a trunk", options,
                               read_key=_keys("3", "4", "ENTER"),
                               stream=io.StringIO(), numbered=True, boxed=False)

    assert chosen == "trunk 33"


def test_q_selects_the_quit_row_when_the_menu_has_one():
    """The footer advertises Q, so Q has to do exactly what clicking Quit does."""
    import io

    stream = io.StringIO()
    chosen = _select_with_keys("Options", ["Convert", "Quit"],
                               read_key=_keys("q"), stream=stream)

    assert chosen == "Quit"


def test_q_backs_out_of_a_menu_without_a_quit_row():
    """Trunk lists have no Quit row, so Q means back out - it must never kill the app."""
    import io

    with pytest.raises(Cancelled):
        _select_with_keys("pick a trunk", ["BTCL", "NUSO"],
                          read_key=_keys("q"), stream=io.StringIO())


def test_h_shows_help_then_returns_to_the_same_row():
    """Help is an overlay: dismissing it must not move the cursor or pick a row."""
    import io

    stream = io.StringIO()
    stream.isatty = lambda: False
    keys = _keys("DOWN", "h", "x", "ENTER")

    chosen = _select_with_keys("Options", ["A", "B", "C"], read_key=keys, stream=stream)

    assert chosen == "B"
    assert "Enter" in stream.getvalue()


def test_footer_only_advertises_bindings_that_work():
    """No colour, no tty: the help overlay cannot be redrawn, so H is not offered."""
    from prompting import _footer_line

    assert "H Help" in _footer_line("↑/↓ Navigate", True, help_ok=True)
    assert "H Help" not in _footer_line("↑/↓ Navigate", True, help_ok=False)
    assert "Q Quit" not in _footer_line("↑/↓ Navigate", True, quit_ok=False)


def test_selector_is_drawn_as_a_closed_box():
    """Every bordered row shares one width, so the panel reads as a box, not ragged text."""
    import io

    stream = io.StringIO()
    _select_with_keys("Options", ["A", "B"], read_key=_keys("ENTER"), stream=stream,
                      notes=["one", ""])

    bordered = [line for line in stream.getvalue().splitlines()
                if line.strip().startswith((console.glyphs.tl, console.glyphs.v,
                                            console.glyphs.bl))]
    widths = {visible_len(line) for line in bordered}
    assert len(bordered) == 4
    assert len(widths) == 1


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


def test_select_rows_never_exceed_the_terminal_width(monkeypatch):
    """A row that wraps breaks the cursor maths and reprints the whole list every keypress."""
    import io

    monkeypatch.setattr("shutil.get_terminal_size", lambda *_: os.terminal_size((80, 24)))
    long_options = [
        "Connexum · Connexum TRANSFER ONLY CONV TRAFFIC  (prefix 8686# · "
        "Connexum TRANSFER ONLY CONV Rate #80)",
        "Ringer · Ringer CONV 45 ( NO TRACEBACK POTENTIAL CLIENT )  (Ringer CONV 45 "
        "( NO TRACEBACK POTENTIAL CLIENT ) 11/24/2026 #217)",
    ]
    stream = io.StringIO()

    _select_with_keys("pick a trunk", long_options, read_key=_keys("ENTER"), stream=stream)

    rows = [line for line in stream.getvalue().splitlines() if line.strip()]
    assert rows, "nothing was drawn"
    assert max(visible_len(row) for row in rows) <= 80


def test_select_windows_a_long_list(monkeypatch):
    """56 trunks must not all be drawn at once."""
    import io

    monkeypatch.setattr("shutil.get_terminal_size", lambda *_: os.terminal_size((80, 24)))
    options = [f"trunk {i:02d}" for i in range(56)]
    stream = io.StringIO()

    _select_with_keys("pick a trunk", options, read_key=_keys("ENTER"), stream=stream)

    drawn = [line for line in stream.getvalue().splitlines() if "trunk " in line]
    assert len(drawn) < len(options)
    assert "of 56" in stream.getvalue()


def test_the_unboxed_picker_still_shows_the_visible_window(monkeypatch):
    """The trunk list has no border, but the user still needs '1-14 of 56'."""
    import io

    monkeypatch.setattr("shutil.get_terminal_size", lambda *_: os.terminal_size((80, 24)))
    options = [f"trunk {i:02d}" for i in range(56)]
    stream = io.StringIO()

    _select_with_keys("pick a trunk", options, read_key=_keys("ENTER"),
                      stream=stream, numbered=True, boxed=False)

    out = stream.getvalue()
    assert "pick a trunk" in out
    assert "of 56" in out


def test_the_unboxed_picker_marks_the_active_row(monkeypatch):
    """Without a box, a coloured terminal still needs a visible cursor (the old bug)."""
    monkeypatch.setattr("prompting.console.color_ok", lambda: True)
    monkeypatch.setattr("prompting.console.unicode_ok", lambda: False)
    monkeypatch.setattr("prompting.console.cursor_ok", lambda: True)
    stream = _TtyStream()

    _select_with_keys("pick a trunk", ["one", "two"],
                      read_key=_keys("DOWN", "ENTER"), stream=stream,
                      numbered=True, boxed=False)

    assert "> 2. two" in stream.getvalue()


class _TtyStream(__import__("io").StringIO):
    """Reports itself as a terminal so the ANSI redraw path is exercised."""

    def isatty(self):
        return True

    @property
    def encoding(self):
        return "utf-8"


def test_select_scrolls_to_keep_the_cursor_visible(monkeypatch):
    monkeypatch.setattr("shutil.get_terminal_size", lambda *_: os.terminal_size((80, 24)))
    monkeypatch.setattr("prompting.console.cursor_ok", lambda: True)
    options = [f"trunk {i:02d}" for i in range(40)]
    stream = _TtyStream()

    chosen = _select_with_keys("pick a trunk", options,
                               read_key=_keys(*(["DOWN"] * 30 + ["ENTER"])),
                               stream=stream)

    body = stream.getvalue()
    assert chosen == options[30]
    assert "of 40" in body            # windowed header
    assert "trunk 30" in body         # the cursor row was drawn as it scrolled


def test_collapsed_summary_stays_on_one_line(monkeypatch):
    monkeypatch.setattr("shutil.get_terminal_size", lambda *_: os.terminal_size((80, 24)))
    monkeypatch.setattr("prompting.console.cursor_ok", lambda: True)
    stream = _TtyStream()

    long = "NUSO · NUSO PLATINUM Trunk  (NUSO Platinum Plus 11_02_2026 #172)"
    _select_with_keys("pick a trunk", [long], read_key=_keys("ENTER"), stream=stream)

    summary = [line for line in stream.getvalue().splitlines()
               if "pick a trunk" in line and "›" in line]
    assert summary, "no collapsed summary was drawn"
    assert visible_len(summary[-1]) <= 80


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
    assert f"{console.glyphs.prompt} billing cycle" in output.replace("\033[1m", "").replace("\033[0m", "")
    assert "› 6/6" in output
    assert "? billing cycle" not in output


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


# --- multi-select picker --------------------------------------------------
#
# Choosing "some inbox files" had no UI at all: the inbox flow took everything, and the only way
# to narrow it was to type a path. Space toggles, Enter confirms, Esc backs out.

def _many(keys, options=("a.csv", "b.csv", "c.csv")):
    import io

    stream = io.StringIO()
    chosen = _select_many("which files?", list(options), read_key=_keys(*keys), stream=stream)
    return chosen, stream.getvalue()


def test_space_toggles_a_row():
    chosen, _ = _many(["DOWN", " ", "ENTER"])
    assert chosen == ["b.csv"]


def test_toggling_twice_removes_it():
    """Space is a toggle, not a select: the same row twice leaves it out."""
    chosen, _ = _many([" ", " ", "DOWN", " ", "ENTER"])
    assert chosen == ["b.csv"]


def test_enter_confirms_everything_ticked():
    chosen, _ = _many([" ", "DOWN", " ", "ENTER"])
    assert chosen == ["a.csv", "b.csv"]


def test_a_selects_all_and_n_selects_none():
    chosen, _ = _many(["a", "ENTER"])
    assert chosen == ["a.csv", "b.csv", "c.csv"]

    chosen, _ = _many(["a", "n", " ", "ENTER"])
    assert chosen == ["a.csv"]


def test_confirming_nothing_warns_and_stays(capsys):
    """An empty selection is not a confirmation - stay put rather than convert nothing."""
    chosen, _ = _many(["ENTER", " ", "ENTER"])

    assert chosen == ["a.csv"]
    assert "nothing is selected" in capsys.readouterr().out


def test_esc_cancels_the_picker():
    with pytest.raises(Cancelled):
        _many(["ESC"])


def test_the_picker_shows_a_tick_and_a_count(monkeypatch):
    """The middle state matters: a ticked box and a running count, before confirming."""
    import io

    class Tty(io.StringIO):
        def isatty(self):
            return True

    monkeypatch.setattr("prompting.console.cursor_ok", lambda: True)
    stream = Tty()

    _select_many("which files?", ["a.csv", "b.csv"],
                 read_key=_keys(" ", "ENTER"), stream=stream)

    output = stream.getvalue()
    assert "1 selected" in output
    assert "☑" in output or "[x]" in output


def test_preselected_rows_start_ticked():
    import io

    stream = io.StringIO()
    chosen = _select_many("which?", ["a.csv", "b.csv"], read_key=_keys("ENTER"),
                          stream=stream, preselected=[1])
    assert chosen == ["b.csv"]


def test_ask_many_falls_back_to_numbers_without_keys(monkeypatch):
    """No key reading (piped, older terminal): comma-separated numbers still work."""
    monkeypatch.setattr("prompting._can_read_keys", lambda: False)
    monkeypatch.setattr(sys, "stdin", _Stdin(tty=True))

    chosen = ask_many(lambda _q: "1, 3", "which files?", ["a.csv", "b.csv", "c.csv"])

    assert chosen == ["a.csv", "c.csv"]


def test_ask_many_blank_means_everything(monkeypatch):
    monkeypatch.setattr("prompting._can_read_keys", lambda: False)
    monkeypatch.setattr(sys, "stdin", _Stdin(tty=True))

    chosen = ask_many(lambda _q: "", "which files?", ["a.csv", "b.csv"])

    assert chosen == ["a.csv", "b.csv"]


# --- POSIX escape-sequence decoding -----------------------------------------

def _bytes(*chars):
    """A read_byte callable that returns the next character."""
    pending = iter(chars)
    return lambda: next(pending)


def _ready():
    return True


def _not_ready():
    return False


def test_a_bare_escape_does_not_wait_for_another_byte():
    """On a POSIX terminal ESC is a complete key on its own; blocking here froze the UI."""
    assert _decode_posix_key(_bytes(), _not_ready, "\x1b") == "ESC"


def test_posix_arrow_sequences():
    assert _decode_posix_key(_bytes("[", "A"), _ready, "\x1b") == "UP"
    assert _decode_posix_key(_bytes("[", "B"), _ready, "\x1b") == "DOWN"
    assert _decode_posix_key(_bytes("[", "C"), _ready, "\x1b") == "RIGHT"
    assert _decode_posix_key(_bytes("[", "D"), _ready, "\x1b") == "LEFT"


def test_posix_home_and_end_variants():
    assert _decode_posix_key(_bytes("[", "H"), _ready, "\x1b") == "HOME"
    assert _decode_posix_key(_bytes("[", "F"), _ready, "\x1b") == "END"
    assert _decode_posix_key(_bytes("O", "H"), _ready, "\x1b") == "HOME"
    assert _decode_posix_key(_bytes("O", "F"), _ready, "\x1b") == "END"
    assert _decode_posix_key(_bytes("[", "1", "~"), _ready, "\x1b") == "HOME"
    assert _decode_posix_key(_bytes("[", "4", "~"), _ready, "\x1b") == "END"


def test_posix_delete_sequence():
    assert _decode_posix_key(_bytes("[", "3", "~"), _ready, "\x1b") == "DELETE"


def test_posix_plain_key_uses_the_common_mapping():
    assert _decode_posix_key(_bytes(), _ready, "\r") == "ENTER"
    assert _decode_posix_key(_bytes(), _ready, "\x03") == "CTRL_C"


# --- Windows console key decoding ------------------------------------------

class _Msvcrt:
    def __init__(self, chars):
        self._chars = iter(chars)

    def getwch(self):
        return next(self._chars)


def _windows_key(monkeypatch, *chars):
    monkeypatch.setitem(sys.modules, "msvcrt", _Msvcrt(chars))
    return _read_key_windows()


@pytest.mark.parametrize("chars,expected", [
    (("\xe0", "P"), "DOWN"),
    (("\xe0", "H"), "UP"),
    (("\xe0", "K"), "LEFT"),
    (("\xe0", "M"), "RIGHT"),
    (("\x00", "G"), "HOME"),
    (("\x00", "O"), "END"),
    (("\xe0", "S"), "DELETE"),
    (("\r",), "ENTER"),
    (("\x03",), "CTRL_C"),
    (("q",), "q"),
])
def test_windows_console_keys(monkeypatch, chars, expected):
    assert _windows_key(monkeypatch, *chars) == expected
