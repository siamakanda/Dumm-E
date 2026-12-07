"""Interactive prompting: one place that decides what "no human available" means."""
from __future__ import annotations

import getpass
import os
import shutil
import sys
from typing import Callable, Sequence

from domain import MissingInput
from ui import _is_tty, console, visible_len

Ask = Callable[[str], str]
Validate = Callable[[str], object]


def _require_tty(question: str) -> None:
    if not sys.stdin or not sys.stdin.isatty():
        raise MissingInput(f"{question} - not interactive; pass the matching flag")


def _prompt_line(question: str, note: str = "") -> str:
    _require_tty(question)
    try:
        return input(f"{console.lead(question, note)} {console.dim('›')} ").strip()
    except EOFError:
        raise MissingInput(f"{question} - no input available; pass the matching flag")


class InteractiveAsk:
    """Prompt helper supporting text input, arrow-key selection, and pre-filled defaults."""

    def __call__(self, question: str) -> str:
        return _prompt_line(question)

    def select(
        self,
        question: str,
        options: Sequence[str],
        *,
        custom_label: str = "Custom",
        custom_default: str | None = None,
        validate: Validate | None = None,
        notes: Sequence[str] | None = None,
    ) -> str:
        _require_tty(question)
        if _can_read_keys():
            has_custom = custom_default is not None
            menu = list(options) + ([custom_label] if has_custom else [])
            menu_notes = list(notes) if notes else ["" for _ in menu]
            if has_custom and notes:
                menu_notes.append("")
            while True:
                chosen = _select_with_keys(
                    question, menu,
                    omit_summary_for=custom_label if has_custom else None,
                    notes=menu_notes or None,
                )
                if has_custom and chosen == custom_label:
                    return _prompt_until_valid(
                        lambda prefill: _input_with_default(f"{question} (custom)", prefill),
                        str(custom_default),
                        validate,
                    )
                message = _validate(validate, chosen)
                if message is None:
                    return chosen
                console.warn(message)
        return _ask_numbered_choice(
            self,
            question,
            options,
            custom_label=custom_label,
            custom_default=custom_default,
            validate=validate,
        )

    def edit(self, question: str, default: str) -> str:
        """Single-line value pre-filled with ``default`` (empty answer keeps the default)."""
        _require_tty(question)
        if _can_read_keys():
            return _input_with_default(question, default)
        return _prompt_line(question, f"[{default}]") or str(default)


def make_ask() -> Ask:
    """Return a prompt function; fail loudly instead of hanging when not interactive."""
    return InteractiveAsk()


def ask_required(ask, question: str) -> str:
    """Ask, or raise when the caller has no prompt function at all (unit tests, flags)."""
    if ask is None:
        raise MissingInput(f"{question} - pass the matching flag when running non-interactively")
    return ask(question)


def ask_confirm(ask, question: str, *, default: bool = False) -> bool:
    """Ask a yes/no question; empty input returns ``default``."""
    answer = str(ask_required(ask, question)).strip().lower()
    if not answer:
        return default
    return answer in ("y", "yes")


def ask_secret(ask, question: str) -> str:
    """Read a secret without echoing it when a real terminal is attached."""
    if sys.stdin and sys.stdin.isatty():
        try:
            return getpass.getpass(f"{console.lead(question)} ")
        except EOFError:
            raise MissingInput(f"{question} - no input available")
    return str(ask_required(ask, question)).strip()


def ask_choice(
    ask,
    question: str,
    options: Sequence[str],
    *,
    custom_label: str = "Custom",
    custom_default: str | None = None,
    validate: Validate | None = None,
    notes: Sequence[str] | None = None,
) -> str:
    """Select from preset options (with optional custom input), or raise when non-interactive."""
    if ask is None:
        raise MissingInput(f"{question} - pass the matching flag when running non-interactively")
    selector = getattr(ask, "select", None)
    if callable(selector):
        return selector(
            question,
            options,
            custom_label=custom_label,
            custom_default=custom_default,
            validate=validate,
            notes=notes,
        )
    return _ask_numbered_choice(
        ask,
        question,
        options,
        custom_label=custom_label,
        custom_default=custom_default,
        validate=validate,
    )


def _validate(validate: Validate | None, value: str) -> str | None:
    """Run the validator; return the message to show, or ``None`` when the value is good."""
    if validate is None:
        return None
    try:
        validate(value)
    except ValueError as exc:
        return str(exc)
    return None


def _prompt_until_valid(
    reader: Callable[[str], str],
    initial: str,
    validate: Validate | None = None,
) -> str:
    """Read a value starting from ``initial`` and re-prompt with warnings until valid."""
    prefill = initial
    while True:
        value = reader(prefill)
        message = _validate(validate, value)
        if message is None:
            return value
        console.warn(message)
        prefill = value


def ask_prefilled(
    ask,
    question: str,
    default: str,
    *,
    validate: Validate | None = None,
) -> str:
    """Ask for a line pre-filled with ``default`` and re-prompt until ``validate`` accepts it."""
    if ask is None:
        raise MissingInput(f"{question} - pass the matching flag when running non-interactively")
    editor = getattr(ask, "edit", None)

    def _read(prefill: str) -> str:
        if callable(editor):
            return editor(question, prefill)
        return str(ask(f"{question} [{prefill}]")).strip() or prefill

    return _prompt_until_valid(_read, str(default), validate)


def _ask_numbered_choice(
    ask: Ask,
    question: str,
    options: Sequence[str],
    *,
    custom_label: str = "Custom",
    custom_default: str | None = None,
    validate: Validate | None = None,
) -> str:
    """Fallback numbered menu for non-raw-key terminals and injected ``ask`` callbacks."""
    menu = list(options)
    has_custom = custom_default is not None
    if has_custom:
        menu.append(custom_label)

    console.section(question)
    for number, label in enumerate(menu, start=1):
        note = f"default {custom_default}" if has_custom and label == custom_label else ""
        console.item(number, label, note)

    prefill = custom_default
    while True:
        reply = str(ask(question)).strip()
        value = reply
        if reply.isdigit() and 1 <= int(reply) <= len(menu):
            value = menu[int(reply) - 1]
        if has_custom and (value == custom_label or reply.lower() == custom_label.lower()):
            custom_answer = str(ask(f"custom {question}")).strip()
            value = custom_answer or str(prefill)
        message = _validate(validate, value)
        if message is None:
            return value
        console.warn(message)
        if has_custom and value and value != custom_label:
            prefill = value


def _can_read_keys() -> bool:
    """True only when stdin and stdout are real interactive console streams with VT support."""
    if os.environ.get("DUMME_PLAIN"):
        return False
    return (
        sys.stdin is sys.__stdin__
        and _is_tty(sys.stdin)
        and console.stream() is sys.__stdout__
        and console.cursor_ok()
    )


def _read_key() -> str:
    """Read one normalized keypress from the console."""
    if os.name == "nt":
        return _read_key_windows()
    return _read_key_posix()


def _read_key_windows() -> str:
    import msvcrt  # pragma: no cover - Windows console only

    ch = msvcrt.getwch()
    if ch in ("\x00", "\xe0"):
        code = msvcrt.getwch()
        return {
            "H": "UP",
            "P": "DOWN",
            "K": "LEFT",
            "M": "RIGHT",
            "G": "HOME",
            "O": "END",
            "S": "DELETE",
        }.get(code, "")
    return _map_common_key(ch)


def _read_key_posix() -> str:  # pragma: no cover - POSIX terminal only
    import termios
    import tty

    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        ch = sys.stdin.read(1)
        if ch == "\x1b":
            seq = sys.stdin.read(1)
            if seq == "[":
                code = sys.stdin.read(1)
                mapped = {
                    "A": "UP", "B": "DOWN", "C": "RIGHT", "D": "LEFT",
                    "H": "HOME", "F": "END",
                }.get(code)
                if mapped:
                    return mapped
                if code == "3" and sys.stdin.read(1) == "~":
                    return "DELETE"
            return "ESC"
        return _map_common_key(ch)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


def _map_common_key(ch: str) -> str:
    if ch in ("\r", "\n"):
        return "ENTER"
    if ch in ("\x08", "\x7f"):
        return "BACKSPACE"
    if ch == "\x03":
        return "CTRL_C"
    if ch in ("\x04", "\x1a"):
        return "EOF"
    if ch == "\x15":
        return "CTRL_U"
    if ch == "\x1b":
        return "ESC"
    return ch


def _clip_plain(text: str, limit: int) -> str:
    """Hard-clip visible text so a row can never wrap (a wrapped row breaks cursor maths)."""
    if limit <= 0:
        return ""
    return text if len(text) <= limit else text[: max(0, limit - 1)].rstrip() + "…"


def _format_option(label: str, note: str, active: bool, width: int,
                   limit: int | None = None) -> str:
    """One selector row; colour stays outside the padding so the notes column stays true."""
    content = label + " " * (width - len(label)) if note else label
    if note:
        content = f"{content}  {note}"
    if limit is not None:
        content = _clip_plain(content, limit)
    if active:
        return f"  {console.accent(console.glyphs.pointer)} {console.bold(content)}"
    return f"    {content}"


def _window_size(total: int) -> int:
    """How many rows to show at once, leaving room for the header and the lines above."""
    lines = shutil.get_terminal_size((80, 24)).lines
    return max(1, min(total, max(4, lines - 10)))


def _select_with_keys(
    question: str,
    options: Sequence[str],
    *,
    read_key: Callable[[], str] | None = None,
    stream=None,
    omit_summary_for: str | None = None,
    notes: Sequence[str] | None = None,
) -> str:
    """Arrow-key selector: one physical line per row, windowed so long lists stay usable."""
    out = stream if stream is not None else console.stream()
    get_key = read_key or _read_key
    ansi = _is_tty(out) and console.cursor_ok()
    selected = 0
    hint = "↑/↓ · Enter" if console.unicode_ok() else "up/down · Enter"
    notes = list(notes) if notes else ["" for _ in options]
    # Never trust the caller's lengths: a short notes list used to crash the whole panel.
    notes = (notes + ["" for _ in options])[: len(options)]
    width = max(len(option) for option in options)
    # Leave a column spare: writing in the very last cell can wrap on some terminals.
    limit = max(20, shutil.get_terminal_size((80, 24)).columns - 5)
    window = _window_size(len(options))
    top = 0

    def render() -> None:
        for index in range(top, top + window):
            out.write(_format_option(options[index], notes[index], index == selected, width,
                                     limit) + "\n")

    def header() -> str:
        span = f"{top + 1}-{top + window} of {len(options)}" if window < len(options) else ""
        return console.menu_header(question, "  ".join(part for part in (span, hint) if part))

    out.write("\n" + header() + "\n")
    render()
    if ansi:
        out.write("\033[?25l")
    out.flush()

    try:
        while True:
            key = get_key()
            prev = selected
            prev_top = top
            if key in ("UP", "k"):
                selected = max(0, selected - 1)
            elif key in ("DOWN", "j"):
                selected = min(len(options) - 1, selected + 1)
            elif key == "HOME":
                selected = 0
            elif key == "END":
                selected = len(options) - 1
            elif len(key) == 1 and key.isdigit() and 1 <= int(key) <= len(options):
                selected = int(key) - 1
                break
            elif key == "ENTER":
                break
            elif key == "CTRL_C":
                out.write("\n")
                out.flush()
                raise KeyboardInterrupt
            elif key == "EOF":
                out.write("\n")
                out.flush()
                raise MissingInput(f"{question} - no input available; pass the matching flag")

            if selected < top:
                top = selected
            elif selected >= top + window:
                top = selected - window + 1

            if ansi and (selected != prev or top != prev_top):
                out.write(f"\033[{window + 1}A")
                out.write(f"\r\033[2K{header()}\n")
                render()
                out.flush()
    finally:
        if ansi:
            out.write("\033[?25h")
            out.flush()

    chosen = options[selected]
    if ansi:
        total = window + 2
        out.write(f"\033[{total}A")
        for _ in range(total):
            out.write("\r\033[2K\n")
        out.write(f"\033[{total}A")
        if chosen != omit_summary_for:
            head = f"{console.accent(console.glyphs.prompt)} {console.bold(question)}"
            # The summary is one physical line too: size the answer against what is left.
            room = shutil.get_terminal_size((80, 24)).columns - visible_len(head) - 6
            out.write(f"\r{head} {console.dim('›')} {_clip_plain(chosen, max(10, room))}\n")
        out.flush()
    return chosen


def _input_with_default(
    question: str,
    default: str,
    *,
    read_key: Callable[[], str] | None = None,
    stream=None,
) -> str:
    """Single-line text editor pre-filled with ``default`` so the user can edit or accept it."""
    out = stream if stream is not None else console.stream()
    get_key = read_key or _read_key
    ansi = _is_tty(out) and console.cursor_ok()
    prefix = f"{console.lead(question)} {console.dim('›')} "
    buf = list(default)
    cursor = len(buf)

    out.write(prefix + "".join(buf))
    out.flush()

    while True:
        key = get_key()
        if key == "ENTER":
            out.write("\n")
            out.flush()
            return "".join(buf).strip() or default
        if key == "BACKSPACE":
            if cursor > 0:
                del buf[cursor - 1]
                cursor -= 1
        elif key == "DELETE":
            if cursor < len(buf):
                del buf[cursor]
        elif key == "LEFT":
            if cursor > 0:
                cursor -= 1
        elif key == "RIGHT":
            if cursor < len(buf):
                cursor += 1
        elif key == "HOME":
            cursor = 0
        elif key == "END":
            cursor = len(buf)
        elif key == "CTRL_U":
            buf.clear()
            cursor = 0
        elif key == "CTRL_C":
            out.write("\n")
            out.flush()
            raise KeyboardInterrupt
        elif key == "EOF":
            out.write("\n")
            out.flush()
            raise MissingInput(f"{question} - no input available; pass the matching flag")
        elif len(key) == 1 and key.isprintable():
            buf.insert(cursor, key)
            cursor += 1
        else:
            continue

        if ansi:
            tail = f"\033[{len(buf) - cursor}D" if cursor < len(buf) else ""
            out.write(f"\r\033[2K{prefix}{''.join(buf)}{tail}")
            out.flush()
