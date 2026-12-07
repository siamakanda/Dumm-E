"""Terminal presentation: aligned fields, boxed panels, status glyphs and a spinner.

Two voices, deliberately: **section headers are capitalised** (``▍ Options``) and **prompts are
lowercase** (``▸ which trunk?``). Prompts lead with an accent glyph, never a question mark.

Dependency-free on purpose (AGENTS.md asks for minimal dependencies). Everything degrades to
plain ASCII when the output is not a terminal, so piped logs and the test suite stay stable.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Iterable

APP_NAME = "Dumm-E CLI"
INDENT = "  "
LABEL_WIDTH = 13
RULE_WIDTH = 72

_ANSI = re.compile(r"\033\[[0-9;]*m")


@dataclass(frozen=True)
class Glyphs:
    tl: str
    tr: str
    bl: str
    br: str
    h: str
    v: str
    bullet: str
    dot: str
    ok: str
    warn: str
    fail: str
    frames: str
    brand: str
    bar: str
    pointer: str
    prompt: str


UNICODE_GLYPHS = Glyphs(
    tl="╭", tr="╮", bl="╰", br="╯", h="─", v="│",
    bullet="•", dot="·", ok="✓", warn="⚠", fail="✗",
    frames="⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏",
    brand="◆", bar="▍", pointer="❯", prompt="▸",
)
ASCII_GLYPHS = Glyphs(
    tl="+", tr="+", bl="+", br="+", h="-", v="|",
    bullet="*", dot="-", ok="+", warn="!", fail="x",
    frames="|/-\\",
    brand="*", bar="|", pointer=">", prompt=">",
)

_PLAIN_ENV = ("DUMME_PLAIN", "NO_COLOR")
_VT_ENABLED = False


def _is_tty(stream) -> bool:
    try:
        return bool(stream) and stream.isatty()
    except (AttributeError, ValueError):
        return False


def _can_encode(stream, text: str) -> bool:
    encoding = getattr(stream, "encoding", None) or "utf-8"
    try:
        text.encode(encoding)
    except (UnicodeEncodeError, LookupError):
        return False
    return True


def _enable_windows_ansi() -> bool:
    """Turn on virtual-terminal processing once; without it Windows prints raw escapes."""
    global _VT_ENABLED
    if _VT_ENABLED:
        return True
    if os.name != "nt":
        _VT_ENABLED = True
        return True
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        enable_vt = 0x0004
        # CONOUT$ is the real console even when stdout was redirected; GetStdHandle(-11)
        # would hand back a pipe in that case and silently fail.
        handle = kernel32.CreateFileW(
            "CONOUT$", 0x40000000 | 0x80000000, 0x00000003, None, 3, 0, None
        )
        if handle is None or handle == -1:
            handle = kernel32.GetStdHandle(-11)
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        _VT_ENABLED = bool(kernel32.SetConsoleMode(handle, mode.value | enable_vt))
        return _VT_ENABLED
    except Exception:  # pragma: no cover - only on ancient Windows
        return False


def visible_len(text: str) -> int:
    """Length as the terminal sees it: colour codes take no space."""
    return len(_ANSI.sub("", text))


ERROR_WIDTH = 120


def _clip(text: str, width: int = ERROR_WIDTH) -> str:
    return text if len(text) <= width else text[: width - 3].rstrip() + "..."


def _json_detail(body: str) -> str:
    """The human sentence inside a problem-details JSON body, if there is one."""
    if not body:
        return ""
    try:
        payload = json.loads(body)
    except ValueError:
        return ""
    if not isinstance(payload, dict):
        return ""
    return str(payload.get("detail") or payload.get("title") or "").strip()


class Console:
    """Renders the run log. ``configure`` pins a mode; otherwise it is auto-detected per call."""

    def __init__(self, stream=None):
        self._stream = stream
        self._unicode = None
        self._color = None

    # ---- mode ------------------------------------------------------------
    def configure(self, *, unicode: bool | None = None, color: bool | None = None) -> None:
        self._unicode = unicode
        self._color = color

    def stream(self):
        return self._stream if self._stream is not None else sys.stdout

    def _plain(self) -> bool:
        return any(os.environ.get(name) for name in _PLAIN_ENV)

    def unicode_ok(self) -> bool:
        if self._unicode is not None:
            return self._unicode
        stream = self.stream()
        return _is_tty(stream) and not self._plain() and _can_encode(stream, UNICODE_GLYPHS.h)

    def color_ok(self) -> bool:
        if self._color is not None:
            return self._color
        return _is_tty(self.stream()) and not self._plain() and _enable_windows_ansi()

    @property
    def glyphs(self) -> Glyphs:
        return UNICODE_GLYPHS if self.unicode_ok() else ASCII_GLYPHS

    def live(self) -> bool:
        return _is_tty(self.stream()) and not self._plain()

    def cursor_ok(self) -> bool:
        return _is_tty(self.stream()) and _enable_windows_ansi()

    # ---- styling ---------------------------------------------------------
    def _paint(self, code: str, text: str) -> str:
        """Wrap ``text`` in a style, re-opening it after any nested reset.

        Without this, a dim note inside a coloured line cancels the colour for the rest of it.
        """
        if not self.color_ok():
            return text
        reapply = f"\033[0m\033[{code}m"
        body = text.replace("\033[0m", reapply)
        return f"\033[{code}m{body}\033[0m"

    def bold(self, text: str) -> str:
        return self._paint("1", text)

    def dim(self, text: str) -> str:
        return self._paint("2", text)

    def cyan(self, text: str) -> str:
        return self._paint("36", text)

    def blue(self, text: str) -> str:
        return self._paint("34", text)

    def accent(self, text: str) -> str:
        return self._paint("35", text)

    def green(self, text: str) -> str:
        return self._paint("32", text)

    def yellow(self, text: str) -> str:
        return self._paint("33", text)

    def red(self, text: str) -> str:
        return self._paint("31", text)

    # ---- writing ---------------------------------------------------------
    def line(self, text: str = "", *, stream=None) -> None:
        out = stream if stream is not None else self.stream()
        out.write(text + "\n")
        out.flush()

    def blank(self, *, stream=None) -> None:
        self.line("", stream=stream)

    def error(self, text: str) -> None:
        """A fatal, one-line explanation on stderr."""
        self.line(f"{INDENT}{self.red(self.glyphs.fail)} {self.red(text)}", stream=sys.stderr)

    # ---- blocks ----------------------------------------------------------
    def heading(self, text: str) -> None:
        """The run title: name, what is happening, and a rule under it."""
        width = max(24, shutil.get_terminal_size((80, 24)).columns - len(INDENT) * 2 - 4)
        self.blank()
        self.line(f"{INDENT}{self.accent(self.glyphs.bar)} {self.bold(text)}")
        self.line(f"{INDENT}{self.dim(self.glyphs.h * min(width, RULE_WIDTH))}")

    def section(self, text: str) -> None:
        """A block title: a coloured accent bar then the label, so groups read at a glance."""
        self.blank()
        self.line(f"{INDENT}{self.accent(self.glyphs.bar)} {self.bold(text)}")

    def lead(self, question: str, hint: str = "") -> str:
        """The one prompt prefix: accent glyph, bold lowercase question, dim hint."""
        tail = f"  {self.dim(hint)}" if hint else ""
        return f"{INDENT}{self.accent(self.glyphs.prompt)} {self.bold(question)}{tail}"

    def menu_header(self, text: str, hint: str = "") -> str:
        """A section-style line for a selector: ``▍ Options`` with the keys hint pushed right."""
        head = f"{INDENT}{self.accent(self.glyphs.bar)} {self.bold(text)}"
        return f"{head}{f'  {self.dim(hint)}' if hint else ''}"

    def field(self, label: str, value: str, note: str = "", *, stream=None) -> None:
        """``Label    value`` with the label column aligned across every field."""
        tail = f"{INDENT}{self.dim(self.glyphs.dot)} {self.dim(note)}" if note else ""
        self.line(f"{INDENT}{self.dim(label.ljust(LABEL_WIDTH))}{value}{tail}", stream=stream)

    def bullet(self, text: str, note: str = "") -> None:
        tail = f"  {self.dim(note)}" if note else ""
        self.line(f"{INDENT}{INDENT}{self.dim(self.glyphs.bullet)} {text}{tail}")

    def ok(self, text: str, *, stream=None) -> None:
        self.line(f"{INDENT}{self.green(self.glyphs.ok)} {text}", stream=stream)

    def warn(self, text: str, *, stream=None) -> None:
        self.line(f"{INDENT}{self.yellow(self.glyphs.warn)} {self.yellow(text)}", stream=stream)

    def fail(self, text: str, *, stream=None) -> None:
        self.line(f"{INDENT}{self.red(self.glyphs.fail)} {self.red(text)}", stream=stream)

    def reason(self, text) -> str:
        """Condense a raw portal error to one readable line: no JSON envelope, no request id."""
        raw = " ".join(str(text or "").split())
        if not raw:
            return "unknown error"
        head, brace, body = raw.partition("{")
        head = head.strip().rstrip(": -")
        detail = _json_detail(brace + body)
        if detail:
            return _clip(f"{head} - {detail}" if head else detail)
        return _clip(head or raw)

    def item(self, number: int, text: str, note: str = "", width: int = 0) -> None:
        """A numbered menu row; colour goes around the padding so columns stay true."""
        padded = text.ljust(width) if note else text
        tail = f"  {self.dim(note)}" if note else ""
        self.line(f"{INDENT}{self.dim(f'{number:>3}.')} {self.bold(padded)}{tail}")

    def table(self, headers: Iterable[str], rows: Iterable[Iterable[str]]) -> None:
        """A left-aligned grid: dim header, a hairline under it, columns kept true by width."""
        headers = [str(header) for header in headers]
        rows = [[str(cell) for cell in row] for row in rows]
        widths = [visible_len(header) for header in headers]
        for row in rows:
            for index, cell in enumerate(row):
                widths[index] = max(widths[index], visible_len(cell))

        def cells(values: Iterable[str]) -> str:
            padded = (value + " " * (widths[index] - visible_len(value))
                      for index, value in enumerate(values))
            return "  ".join(padded).rstrip()

        rule = self.glyphs.h * (sum(widths) + 2 * (len(widths) - 1))
        self.line(f"{INDENT}{INDENT}{self.dim(cells(headers))}")
        self.line(f"{INDENT}{INDENT}{self.dim(rule)}")
        for row in rows:
            self.line(f"{INDENT}{INDENT}{cells(row)}")

    def panel(self, title: str, rows: Iterable[str]) -> None:
        """A rounded box with the title set into the top border."""
        rows = [row for row in rows]
        g = self.glyphs
        title_width = visible_len(title)
        widest = max([visible_len(row) for row in rows] + [title_width + 4])
        width = widest + 2
        fill = max(0, width - title_width - 3)
        self.line(f"{INDENT}{g.tl}{g.h} {self.bold(title)} {g.h * fill}{g.tr}")
        for row in rows:
            padding = " " * (width - 2 - visible_len(row))
            self.line(f"{INDENT}{g.v} {row}{padding} {g.v}")
        self.line(f"{INDENT}{g.bl}{g.h * width}{g.br}")

    def banner(self, subtitle: str = "") -> None:
        """The opening banner: the app wordmark in a box, once per run."""
        self.blank()
        rows = [self.dim(subtitle)] if subtitle else []
        self.panel(f"{self.accent(self.glyphs.brand)} {APP_NAME}", rows)

    @contextmanager
    def spinner(self, label: str):
        """A live spinner while a blocking call runs; a no-op when nobody is watching."""
        if not self.live():
            yield
            return
        run = _Spin(self.stream(), f"{INDENT}{INDENT}", self.glyphs.frames, label)
        run.start()
        try:
            yield
        finally:
            run.stop()


class _Spin:
    """Draws one animated line on its own thread, then wipes exactly what it drew."""

    INTERVAL = 0.08

    def __init__(self, stream, indent: str, frames: str, label: str):
        self._stream = stream
        self._indent = indent
        self._frames = frames
        self._label = label
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._spin, daemon=True)
        self._drawn = 0

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=1)
        self._write("\r" + " " * self._drawn + "\r")

    def _spin(self) -> None:
        index = 0
        while not self._stop.wait(self.INTERVAL):
            line = f"{self._indent}{self._frames[index % len(self._frames)]} {self._label}"
            self._drawn = max(self._drawn, visible_len(line))
            if not self._write(f"\r{line}"):
                return
            index += 1

    def _write(self, text: str) -> bool:
        try:
            self._stream.write(text)
            self._stream.flush()
            return True
        except (ValueError, OSError):  # pragma: no cover - stream closed mid-spin
            return False


console = Console()
