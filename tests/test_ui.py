"""The presentation layer: alignment, colour, ASCII fallback and the spinner."""
import io
import os
import pathlib
import sys
import time

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

from ui import APP_VERSION, ASCII_GLYPHS, UNICODE_GLYPHS, Console, visible_len


class FakeStream(io.StringIO):
    """A StringIO that reports a tty and a settable encoding, like a real console."""

    def __init__(self, tty=True, encoding="utf-8"):
        super().__init__()
        self._tty = tty
        self._encoding = encoding

    def isatty(self):
        return self._tty

    @property
    def encoding(self):
        return self._encoding


def make(*, unicode=True, color=False, tty=True):
    stream = FakeStream(tty=tty)
    console = Console(stream)
    console.configure(unicode=unicode, color=color)
    return console, stream


# --- alignment -------------------------------------------------------------

def test_visible_len_ignores_colour_codes():
    assert visible_len("\033[31mred\033[0m") == 3
    assert visible_len("plain") == 5


def test_fields_align_on_one_column():
    console, stream = make()

    console.field("Trunk", "BTCL TNT TRUNK")
    console.field("LRN billing", "on")

    first, second = stream.getvalue().splitlines()
    assert first.index("BTCL") == second.index("on")


def test_long_labels_still_leave_a_gap():
    console, stream = make()

    console.field("A very long label indeed", "value")

    assert "value" in stream.getvalue()
    assert not stream.getvalue().count("labelvalue")


def test_field_note_is_appended():
    console, stream = make()

    console.field("Trunk", "BTCL TNT TRUNK", "BTCL")

    text = stream.getvalue()
    assert "BTCL TNT TRUNK" in text
    assert text.rstrip().endswith("BTCL")


# --- colour ----------------------------------------------------------------

def test_colour_is_emitted_when_enabled():
    console, stream = make(color=True)

    console.ok("created")

    assert "\033[32m" in stream.getvalue()


def test_colour_is_absent_when_disabled():
    console, stream = make(color=False)

    console.ok("created")
    console.fail("nope")
    console.warn("careful")

    assert "\033[" not in stream.getvalue()


def test_no_color_environment_wins(monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    stream = FakeStream(tty=True)
    console = Console(stream)
    console.configure(unicode=None, color=None)

    console.ok("created")

    assert "\033[" not in stream.getvalue()


# --- ASCII / unicode fallback ---------------------------------------------

def test_panel_uses_box_drawing_when_unicode_is_on():
    console, stream = make(unicode=True)

    console.panel("Title", ["one", "two"])

    text = stream.getvalue()
    assert UNICODE_GLYPHS.tl in text and UNICODE_GLYPHS.bl in text


def test_panel_falls_back_to_ascii():
    console, stream = make(unicode=False)

    console.panel("Title", ["one"])

    text = stream.getvalue()
    assert ASCII_GLYPHS.tl in text
    assert UNICODE_GLYPHS.tl not in text


def test_non_tty_gets_ascii_and_no_colour():
    stream = FakeStream(tty=False)
    console = Console(stream)
    console.configure(unicode=None, color=None)

    console.ok("created")
    console.panel("Title", ["row"])

    text = stream.getvalue()
    assert "\033[" not in text
    assert ASCII_GLYPHS.ok in text


def test_stream_that_cannot_encode_unicode_falls_back():
    """cp1252 has no box-drawing characters, so the panel must degrade to ASCII."""
    stream = FakeStream(tty=True, encoding="cp1252")

    console = Console(stream)
    console.configure(unicode=None, color=None)

    assert console.glyphs is ASCII_GLYPHS


# --- panels ----------------------------------------------------------------

def test_panel_rows_are_padded_to_one_width():
    console, stream = make()

    console.panel("T", ["short", "a much longer row"])

    lines = [line for line in stream.getvalue().splitlines() if line.strip()]
    widths = {visible_len(line) for line in lines}
    assert len(widths) == 1


def test_panel_keeps_colour_out_of_the_width_maths():
    console, stream = make(unicode=True, color=True)

    console.panel("T", ["plain", console.green("coloured")])

    lines = [line for line in stream.getvalue().splitlines() if line.strip()]
    assert len({visible_len(line) for line in lines}) == 1


def test_panel_title_sits_in_the_top_border():
    console, stream = make()

    console.panel("Deck", ["x"])

    assert "Deck" in stream.getvalue().splitlines()[0]


# --- status glyphs ---------------------------------------------------------

def test_ok_warn_fail_use_their_own_glyphs():
    console, stream = make(unicode=True)

    console.ok("a")
    console.warn("b")
    console.fail("c")

    text = stream.getvalue()
    assert UNICODE_GLYPHS.ok in text
    assert UNICODE_GLYPHS.warn in text
    assert UNICODE_GLYPHS.fail in text


def test_error_writes_to_stderr_not_the_console_stream(capsys):
    """A fatal error belongs on stderr so it survives a redirected stdout."""
    stream = FakeStream()
    console = Console(stream)
    console.configure(unicode=False, color=False)

    console.error("boom")

    assert "boom" in capsys.readouterr().err
    assert stream.getvalue() == ""


# --- error reasons ---------------------------------------------------------

def test_reason_lifts_the_detail_out_of_a_problem_details_body():
    console, _ = make()

    reason = console.reason(
        'get deck 237 failed (404): {"type":"about:blank","title":"not found","status":404,'
        '"detail":"Rate deck not found.","instance":"/admin/v1/rate-decks/237",'
        '"request_id":"2f65211df93cef8e"}')

    assert reason == "get deck 237 failed (404) - Rate deck not found."


def test_reason_drops_the_json_when_it_has_nothing_to_say():
    console, _ = make()

    reason = console.reason('get deck 1 failed (500): {"status":500}')

    assert reason == "get deck 1 failed (500)"
    assert reason == console.reason('get deck 1 failed (500): {"status":500}\n')


def test_reason_passes_plain_text_through_and_clips_the_rest():
    console, _ = make()

    assert console.reason("portal down") == "portal down"
    assert console.reason("") == "unknown error"
    assert console.reason(None) == "unknown error"
    assert len(console.reason("x" * 500)) <= 120


# --- spinner ---------------------------------------------------------------

def test_spinner_is_silent_when_not_a_tty():
    stream = FakeStream(tty=False)
    console = Console(stream)
    console.configure(unicode=None, color=None)

    with console.spinner("working"):
        pass

    assert stream.getvalue() == ""


def test_spinner_clears_its_line(monkeypatch):
    """The label must not be left smeared across the next print."""
    stream = FakeStream(tty=True)
    console = Console(stream)
    console.configure(unicode=False, color=False)

    with console.spinner("uploading"):
        pass

    assert "\r" in stream.getvalue()
    assert stream.getvalue().endswith("\r")


def test_spinner_clears_exactly_the_width_it_drew():
    """Clearing a fixed width leaves trailing spaces on the next line - a visible bug."""
    stream = FakeStream(tty=True)
    console = Console(stream)
    console.configure(unicode=False, color=False)

    with console.spinner("uploading"):
        time.sleep(0.2)          # let at least one frame be drawn

    # The stream ends with "...<frame>\r<spaces>\r"; the run of spaces is the clear.
    text = stream.getvalue()
    segments = text.split("\r")
    framed = [part for part in segments if part.strip()]
    assert framed, "the spinner never drew a frame"
    cleared = segments[-2]
    assert set(cleared) <= {" "}
    assert len(cleared) <= max(len(part) for part in framed) + 1


def test_spinner_leaves_stdout_usable():
    stream = FakeStream(tty=True)
    console = Console(stream)
    console.configure(unicode=False, color=False)

    with console.spinner("uploading"):
        pass
    console.ok("finished")

    assert "finished" in stream.getvalue()


# --- headings --------------------------------------------------------------

def test_heading_prints_a_title_and_a_rule():
    console, stream = make()

    console.heading("Run summary")

    lines = [line for line in stream.getvalue().splitlines() if line.strip()]
    assert "Run summary" in lines[0]
    assert set(lines[1].strip()) == {UNICODE_GLYPHS.h}


def test_banner_boxes_the_app_name_and_inlines_the_context():
    """One row: wordmark and version on the left, the run's context pushed to the right."""
    console, stream = make(unicode=True)

    console.banner("carrier rate deck converter")

    lines = [line for line in stream.getvalue().splitlines() if line.strip()]
    assert len(lines) == 2
    assert "Dumm-E CLI" in lines[0]
    assert "carrier rate deck converter" in lines[0]
    assert lines[0].index("Dumm-E CLI") < lines[0].index("carrier rate deck converter")
    assert len({visible_len(line) for line in lines}) == 1


def test_banner_is_ascii_when_unicode_is_off():
    console, stream = make(unicode=False)

    console.banner("subtitle")

    text = stream.getvalue()
    assert ASCII_GLYPHS.tl in text
    assert UNICODE_GLYPHS.tl not in text


def test_banner_without_a_subtitle_is_a_single_row_box():
    console, stream = make(unicode=True)

    console.banner()

    lines = [line for line in stream.getvalue().splitlines() if line.strip()]
    assert len(lines) == 2
    assert "Dumm-E CLI" in lines[0]
    assert f"v{APP_VERSION}" in lines[0]


def test_bullet_indents_deeper_than_a_label():
    """List items sit under their field, not flush with the labels."""
    console, stream = make()

    console.field("Files", "2 converted")
    console.bullet("one.csv")

    lines = stream.getvalue().splitlines()
    assert lines[0].index("Files") < lines[1].index(UNICODE_GLYPHS.bullet)


# --- tables ----------------------------------------------------------------

def test_table_aligns_every_column():
    console, stream = make()

    console.table(("ID", "STATUS"), [("1", "pending"), ("22", "done")])

    lines = [line for line in stream.getvalue().splitlines() if line.strip()]
    header, rule, first, second = lines
    assert "ID" in header and "STATUS" in header
    assert first.index("pending") == second.index("done")
    assert first.index("pending") == header.index("STATUS")
    assert set(rule.strip()) == {UNICODE_GLYPHS.h}


def test_table_keeps_colour_out_of_the_width_maths():
    console, stream = make(unicode=True, color=True)

    console.table(("ID", "STATUS"),
                  [("1", "pending"), ("22", console.green("done!"))])

    lines = [line for line in stream.getvalue().splitlines() if line.strip()]
    starts = {visible_len(line.split("pending")[0].split("done!")[0]) for line in lines[2:]}
    assert len(starts) == 1


def test_section_uses_the_accent_bar():
    console, stream = make(unicode=True)

    console.section("Status")

    first = [line for line in stream.getvalue().splitlines() if line.strip()][0]
    assert UNICODE_GLYPHS.bar in first
    assert "Status" in first


def test_cursor_ok_requires_tty_and_vt_support(monkeypatch):
    console_tty, _ = make(tty=True)
    monkeypatch.setattr("ui._enable_windows_ansi", lambda: True)
    assert console_tty.cursor_ok() is True

    console_pipe, _ = make(tty=False)
    assert console_pipe.cursor_ok() is False


# --- frames ----------------------------------------------------------------

def test_panel_width_never_exceeds_the_terminal(monkeypatch):
    """A box one cell too wide pushes the terminal into a wrap and breaks the redraw."""
    monkeypatch.setattr("shutil.get_terminal_size", lambda *_: os.terminal_size((80, 24)))
    console, _ = make()

    assert console.panel_width() <= 80 - 2 * len("  ")


def test_panel_width_has_a_floor_on_a_tiny_terminal(monkeypatch):
    monkeypatch.setattr("shutil.get_terminal_size", lambda *_: os.terminal_size((20, 24)))
    console, _ = make()

    assert console.panel_width() >= 48


def test_every_box_line_is_the_same_visible_width():
    console, stream = make()

    console.panel("Status", ["one", console.dim("two"), ""])

    widths = {visible_len(line) for line in stream.getvalue().splitlines()}
    assert len(widths) == 1


def test_box_top_pushes_the_right_inset_to_the_edge():
    console, stream = make()

    console.panel("Status", ["row"], right="(0)")

    top = stream.getvalue().splitlines()[0]
    assert "Status" in top and "(0)" in top
    assert top.index("(0)") > len(top) // 2


def test_box_top_accepts_a_hint_between_title_and_fill():
    console, stream = make()

    console.line(console.box_top("Options", hint="↑/↓"))

    top = stream.getvalue().splitlines()[0]
    assert top.index("Options") < top.index("↑/↓")


def test_split_content_right_aligns_without_a_border():
    console, _ = make()
    width = 40

    row = console.split_content("Alpha", "(3)", width=width)

    assert visible_len(row) == width - 4
    assert row.startswith("Alpha")
    assert row.endswith("(3)")


def test_clip_visible_is_ansi_aware():
    """Clipping must count visible cells and close any style it opened."""
    from ui import clip_visible

    clipped = clip_visible("\033[31mabcdefgh\033[0m", 4)

    assert visible_len(clipped) == 4
    assert clipped.endswith("\033[0m")


def test_clip_visible_leaves_short_text_alone():
    from ui import clip_visible

    assert clip_visible("abc", 10) == "abc"


def test_badge_pairs_a_word_with_the_level_colour():
    """Colour alone is not a signal; the badge always carries the word too."""
    console, stream = make(color=True)

    console.line(console.badge("OK", "ok"))
    console.line(console.badge("FAIL", "fail"))

    text = stream.getvalue()
    assert "[OK]" in text and "[FAIL]" in text
    assert "\033[32m" in text and "\033[31m" in text


# --- screen refresh --------------------------------------------------------

def test_clear_wipes_a_real_terminal(monkeypatch):
    monkeypatch.setattr("ui._enable_windows_ansi", lambda: True)
    console, stream = make(tty=True)

    console.clear()

    assert "\033[2J" in stream.getvalue()


def test_clear_is_a_no_op_when_piped(monkeypatch):
    """A redirected log must never receive a screen-clear sequence."""
    monkeypatch.setattr("ui._enable_windows_ansi", lambda: True)
    console, stream = make(tty=False)

    console.clear()

    assert stream.getvalue() == ""


def test_clear_is_a_no_op_under_plain_mode(monkeypatch):
    monkeypatch.setenv("DUMME_PLAIN", "1")
    monkeypatch.setattr("ui._enable_windows_ansi", lambda: True)
    stream = FakeStream(tty=True)
    console = Console(stream)
    console.configure(unicode=None, color=None)

    console.clear()

    assert stream.getvalue() == ""


def test_pause_returns_immediately_when_piped(monkeypatch):
    """A piped --menu must not block waiting for a keypress nobody will send."""
    console, stream = make(tty=False)

    console.pause()

    assert stream.getvalue() == ""


def test_pause_waits_for_one_key_on_a_terminal(monkeypatch):
    monkeypatch.setattr("ui._enable_windows_ansi", lambda: True)
    console, stream = make(tty=True)
    pressed = []

    def fake_read_key():
        pressed.append(True)
        return "ENTER"

    monkeypatch.setattr("prompting._read_key", fake_read_key)

    console.pause()

    assert pressed == [True]
    assert "press any key" in stream.getvalue()
