"""Interactive prompting: one place that decides what "no human available" means."""
from __future__ import annotations

import os
import select
import shutil
import sys
from typing import Callable, Sequence

from domain import Cancelled, MissingInput
from ui import INDENT, _is_tty, console, visible_len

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
        numbered: bool = False,
        boxed: bool = True,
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
                    numbered=numbered,
                    boxed=boxed,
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


def ask_choice(
    ask,
    question: str,
    options: Sequence[str],
    *,
    custom_label: str = "Custom",
    custom_default: str | None = None,
    validate: Validate | None = None,
    notes: Sequence[str] | None = None,
    numbered: bool = False,
    boxed: bool = True,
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
            numbered=numbered,
            boxed=boxed,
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
        if not reply:
            # With no key reading there is no ESC, so a blank line is the only way back.
            raise Cancelled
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
        first = _read_byte(fd)
        return _decode_posix_key(lambda: _read_byte(fd), lambda: _byte_ready(fd), first)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


def _read_byte(fd: int) -> str:
    """One raw byte from the terminal, decoded as text; ``"EOF"`` at end of input."""
    data = os.read(fd, 1)
    return data.decode("utf-8", "ignore") if data else "EOF"


def _byte_ready(fd: int, timeout: float = 0.05) -> bool:
    """Whether another byte is already waiting, without blocking indefinitely."""
    return bool(select.select([fd], [], [], timeout)[0])


def _decode_posix_key(read_byte, wait, first: str) -> str:
    """Decode one key from a POSIX terminal, including the ``ESC`` prefix.

    ``wait()`` must report whether another byte is available without blocking. A bare ESC is
    a complete key on its own; blocking for a second byte is what froze the UI on Linux/macOS.
    """
    if first != "\x1b":
        return _map_common_key(first)

    if not wait():
        return "ESC"

    second = read_byte()
    if second == "[":
        if not wait():
            return "ESC"
        third = read_byte()
        mapped = {
            "A": "UP", "B": "DOWN", "C": "RIGHT", "D": "LEFT",
            "H": "HOME", "F": "END",
        }.get(third)
        if mapped:
            return mapped
        # Home/End/Delete have a numeric form: ESC [ 1~ / 4~ / 3~.
        if third in ("1", "3", "4", "7", "8"):
            if not wait():
                return "ESC"
            if read_byte() == "~":
                return {"1": "HOME", "3": "DELETE", "4": "END",
                        "7": "HOME", "8": "END"}.get(third, "ESC")
        return "ESC"

    if second == "O":
        if not wait():
            return "ESC"
        return {"H": "HOME", "F": "END"}.get(read_byte(), "ESC")

    return "ESC"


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


def _option_content(label: str, note: str, inner: int) -> str:
    """One selector row padded to exactly ``inner`` cells, the note pushed to the right edge."""
    if not note:
        return _clip_plain(label, inner)
    room = max(1, inner - len(note) - 2)
    text = _clip_plain(label, room)
    return f"{text}{' ' * max(1, inner - len(text) - len(note))}{note}"


def _window_size(total: int) -> int:
    """How many rows to show at once, leaving room for the box borders and the footer."""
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
    numbered: bool = False,
    boxed: bool = True,
    width: int | None = None,
) -> str:
    """Arrow-key selector drawn as a panel, windowed so long lists stay usable.

    ``numbered`` prefixes each row with its 1-based position so the 1-9 jump is visible rather
    than hidden behind the footer. ``boxed=False`` drops the border for a list whose rows need
    every column, which is what the trunk picker uses - the numbers keep the alignment readable.

    The drawn block is tracked by its real line count rather than a formula, so a changing
    footer can never leave the cursor out of step with what is on screen.
    """
    out = stream if stream is not None else console.stream()
    get_key = read_key or _read_key
    ansi = _is_tty(out) and console.cursor_ok()
    unicode_ok = console.unicode_ok()
    g = console.glyphs
    key_hint = "↑/↓ Navigate" if unicode_ok else "up/down Navigate"
    notes = list(notes) if notes else ["" for _ in options]
    # Never trust the caller's lengths: a short notes list used to crash the whole panel.
    notes = (notes + ["" for _ in options])[: len(options)]
    width = width or console.panel_width()
    # A boxed row spends four cells on border and padding; an unboxed one spends none.
    chrome = 4 if boxed else 0
    number_width = len(str(len(options))) + 2 if numbered else 0
    inner = max(0, width - chrome)
    window = _window_size(len(options))
    top = 0
    selected = 0
    typed = ""
    drawn = 0
    quit_label = next((option for option in options if option.strip().lower() == "quit"), "")
    footer = _footer_line(key_hint, unicode_ok, help_ok=ansi, quit_ok=bool(quit_label),
                          numbered=numbered)

    def number_gutter(index: int) -> str:
        """`` 12. `` for a numbered list, empty otherwise - padded so columns stay true."""
        return f"{index + 1:>{number_width - 2}}. " if numbered else ""

    def wrap(content: str, active: bool) -> str:
        """One finished row: inside the frame, or bare when the caller asked for no box."""
        if not boxed:
            # A pointer on the active row is the selection cue when there is no box (and no
            # reliable colour). Without it the trunk picker looked static on some terminals.
            marker = f"{g.pointer} " if active else "  "
            return f"{INDENT}{marker}{content}"
        if active:
            return console.highlight(content, width=width)
        return console.box_row(content, width=width)

    def rows() -> list[str]:
        lines = []
        # Without colour the pointer is the only cue, so it takes a gutter on *every* row -
        # otherwise the selected row's note sits two columns left of the others.
        coloured = console.color_ok()
        gutter = "" if coloured else f"{g.pointer} "
        pad = " " * len(gutter)
        gutter_width = 2 if not boxed else len(gutter)
        for index in range(top, top + window):
            room = inner - gutter_width - number_width
            body = _option_content(options[index], notes[index], room)
            content = f"{number_gutter(index)}{body}"
            active = index == selected
            if boxed:
                if active and not coloured:
                    content = f"{gutter}{content}"
                elif not active:
                    content = f"{pad}{content}"
            lines.append(wrap(content, active))
        return lines

    def frame() -> list[str]:
        span = f"{top + 1}-{top + window} of {len(options)}" if window < len(options) else ""
        if boxed:
            lines = [console.box_top(question, hint="", right=span, width=width)]
            lines += rows()
            lines.append(console.box_bottom(width=width))
        else:
            head = f"{INDENT}{console.bold(question)}"
            if span:
                head = f"{head}  {console.dim(span)}"
            lines = [head] + rows()
        if footer:
            lines.append(console.dim(footer))
        return lines

    def erase(count: int) -> None:
        if not ansi:
            return
        out.write(f"\033[{count}A")
        for _ in range(count):
            out.write("\r\033[2K\n")
        out.write(f"\033[{count}A")

    def show_help() -> None:
        """A transient overlay; it is wiped before the panel is redrawn, so the anchor holds."""
        panel = console.boxed(
            "keys",
            [console.dim(line) for line in _help_lines(quit_label, unicode_ok, numbered=numbered)],
            width=width,
        )
        out.write("".join("\r\033[2K" + line + "\n" for line in panel))
        out.flush()
        get_key()
        if ansi:
            erase(len(panel))

    out.write("\n")
    for line in frame():
        out.write(line + "\n")
    drawn = len(frame())
    if ansi:
        out.write("\033[?25l")
    out.flush()

    try:
        while True:
            key = get_key()
            if not (numbered and len(key) == 1 and key.isdigit()):
                typed = ""
            if key in ("UP", "k"):
                selected = max(0, selected - 1)
            elif key in ("DOWN", "j"):
                selected = min(len(options) - 1, selected + 1)
            elif key == "HOME":
                selected = 0
            elif key == "END":
                selected = len(options) - 1
            elif key in ("q", "Q") and quit_label:
                selected = options.index(quit_label)
                break
            elif key in ("h", "H", "?"):
                if ansi:
                    show_help()
                    continue
            elif numbered and len(key) == 1 and key.isdigit():
                # A numbered list may have more than nine rows: type the whole number, then
                # Enter. A short numbered list can still jump on one digit immediately.
                if len(options) <= 9:
                    selected = int(key) - 1
                    break
                typed += key
                if len(typed) > len(str(len(options))):
                    typed = key
                candidate = int(typed)
                if 1 <= candidate <= len(options):
                    selected = candidate - 1
                else:
                    typed = key
                    if 1 <= int(key) <= len(options):
                        selected = int(key) - 1
            elif len(key) == 1 and key.isdigit() and 1 <= int(key) <= len(options):
                selected = int(key) - 1
                break
            elif key == "ENTER":
                break
            elif key == "ESC":
                out.write("\n")
                out.flush()
                raise Cancelled
            elif key == "CTRL_C":
                out.write("\n")
                out.flush()
                raise KeyboardInterrupt
            elif key == "EOF":
                out.write("\n")
                out.flush()
                raise MissingInput(f"{question} - no input available; pass the matching flag")
            elif key in ("q", "Q"):
                out.write("\n")
                out.flush()
                raise Cancelled

            if selected < top:
                top = selected
            elif selected >= top + window:
                top = selected - window + 1

            if ansi:
                fresh = frame()
                if len(fresh) < drawn:
                    erase(drawn - len(fresh))
                out.write(f"\033[{len(fresh)}A")
                for line in fresh:
                    out.write(f"\r\033[2K{line}\n")
                drawn = len(fresh)
                out.flush()
    finally:
        if ansi:
            out.write("\033[?25h")
            out.flush()

    chosen = options[selected]
    if ansi:
        erase(drawn)
        if chosen != omit_summary_for:
            head = f"{console.accent(g.prompt)} {console.bold(question)}"
            # The summary is one physical line too: size the answer against what is left.
            room = shutil.get_terminal_size((80, 24)).columns - visible_len(head) - 6
            out.write(f"\r{head} {console.dim('›')} {_clip_plain(chosen, max(10, room))}\n")
        out.flush()
    return chosen


def _select_many(
    question: str,
    options: Sequence[str],
    *,
    read_key: Callable[[], str] | None = None,
    stream=None,
    notes: Sequence[str] | None = None,
    preselected: Sequence[int] | None = None,
) -> list[str]:
    """Pick any number of rows: SPACE toggles, A/N take all/none, ENTER confirms, ESC backs out.

    Same frame and scrolling as the single selector, with a ``☑``/``☐`` marker and a running
    count in the title, so what is chosen is visible without remembering which rows were toggled.
    """
    out = stream if stream is not None else console.stream()
    get_key = read_key or _read_key
    ansi = _is_tty(out) and console.cursor_ok()
    g = console.glyphs
    on, off = ("☑", "☐") if console.unicode_ok() else ("[x]", "[ ]")
    notes = list(notes) if notes else ["" for _ in options]
    notes = (notes + ["" for _ in options])[: len(options)]
    width = console.panel_width()
    inner = max(0, width - 4)
    window = _window_size(len(options))
    top = 0
    selected = 0
    drawn = 0
    picked = set(preselected or ())

    def marker(index: int) -> str:
        return f"{on} " if index in picked else f"{off} "

    def rows() -> list[str]:
        lines = []
        coloured = console.color_ok()
        for index in range(top, top + window):
            room = inner - len(marker(index)) - (0 if coloured else 2)
            body = _option_content(options[index], notes[index], room)
            content = f"{marker(index)}{body}"
            active = index == selected
            if active and not coloured:
                lines.append(console.box_row(f"{g.pointer} {content}", width=width))
            elif active:
                lines.append(console.highlight(content, width=width))
            else:
                lines.append(console.box_row(f"{'  ' if not coloured else ''}{content}",
                                             width=width))
        return lines

    def frame() -> list[str]:
        span = (f"{top + 1}-{top + window} of {len(options)}"
                if window < len(options) else "")
        count = f"{len(picked)} selected" if picked else "none selected"
        lines = [console.box_top(question, hint="", right=count, width=width)]
        lines += rows()
        lines.append(console.box_bottom(width=width))
        lines.append(console.dim(f"{INDENT}Space toggle  ·  A all  ·  N none  ·  "
                                 f"Enter confirm  ·  Esc back"))
        return lines

    def erase(count_: int) -> None:
        if not ansi:
            return
        out.write(f"\033[{count_}A")
        for _ in range(count_):
            out.write("\r\033[2K\n")
        out.write(f"\033[{count_}A")

    out.write("\n")
    for line in frame():
        out.write(line + "\n")
    drawn = len(frame())
    if ansi:
        out.write("\033[?25l")
    out.flush()

    try:
        while True:
            key = get_key()
            if key in ("UP", "k"):
                selected = max(0, selected - 1)
            elif key in ("DOWN", "j"):
                selected = min(len(options) - 1, selected + 1)
            elif key == "HOME":
                selected = 0
            elif key == "END":
                selected = len(options) - 1
            elif key == " ":
                picked.symmetric_difference_update({selected})
            elif key in ("a", "A"):
                picked = set(range(len(options)))
            elif key in ("n", "N"):
                picked = set()
            elif key == "ENTER":
                if picked:
                    break
                console.warn("nothing is selected - space toggles a row")
                continue
            elif key == "ESC":
                raise Cancelled
            elif key == "CTRL_C":
                raise KeyboardInterrupt
            elif key == "EOF":
                raise MissingInput(f"{question} - no input available; pass the matching flag")

            if selected < top:
                top = selected
            elif selected >= top + window:
                top = selected - window + 1

            if ansi:
                fresh = frame()
                out.write(f"\033[{drawn}A")
                for line in fresh:
                    out.write(f"\r\033[2K{line}\n")
                drawn = len(fresh)
                out.flush()
    finally:
        if ansi:
            out.write("\033[?25h")
            out.flush()

    chosen = [options[index] for index in sorted(picked)]
    if ansi:
        erase(drawn)
        head = f"{console.accent(g.prompt)} {console.bold(question)}"
        room = shutil.get_terminal_size((80, 24)).columns - visible_len(head) - 6
        summary = ", ".join(chosen)
        out.write(f"\r{head} {console.dim('›')} {_clip_plain(summary, max(10, room))}\n")
        out.flush()
    return chosen


def ask_many(ask, question: str, options: Sequence[str], *,
             notes: Sequence[str] | None = None,
             preselected: Sequence[int] | None = None) -> list[str]:
    """Pick several options, with a numbered fallback for terminals that cannot read keys."""
    if ask is None:
        raise MissingInput(f"{question} - pass the matching flag when running non-interactively")
    _require_tty(question)
    if _can_read_keys():
        return _select_many(question, options, notes=notes, preselected=preselected)

    console.section(question)
    for number, (label, note) in enumerate(zip(options, list(notes or []) + [""] * len(options)),
                                           start=1):
        console.item(number, label, note)
    reply = str(ask("numbers to include, comma separated (blank for all)")).strip()
    if not reply:
        return list(options)
    chosen = []
    for part in reply.replace(" ", ",").split(","):
        if part.isdigit() and 1 <= int(part) <= len(options):
            label = options[int(part) - 1]
            if label not in chosen:
                chosen.append(label)
    if not chosen:
        raise ValueError(f"no valid row numbers in {reply!r}")
    return chosen


def _footer_line(key_hint: str, unicode_ok: bool, *, help_ok: bool = True,
                 quit_ok: bool = True, numbered: bool = False) -> str:
    """The key bar under the panel - only bindings that actually work are advertised."""
    jump = "Type number" if numbered else "1-9 Jump"
    parts = [key_hint, "Enter Select", jump, "Esc Back"]
    if quit_ok:
        # Q only means "quit" where a Quit row exists; elsewhere the same key backs out.
        parts.append("Q Quit")
    if help_ok:
        parts.append("H Help")
    sep = "  ·  " if unicode_ok else "  |  "
    return f"{INDENT}{sep.join(parts)}"


def _help_lines(quit_label: str, unicode_ok: bool, *, numbered: bool = False) -> list[str]:
    """What each key does, stated exactly as the selector implements it."""
    updown = "↑/↓" if unicode_ok else "up/down"
    jump = ("type a number, then Enter    jump to that row" if numbered
            else "1-9           jump straight to that row")
    lines = [
        f"{updown} or j/k    move the cursor",
        "Home / End    first or last row",
        "Enter         select the highlighted row",
        jump,
        "H or ?        show this help",
    ]
    lines.append("Esc           back, without choosing")
    if quit_label:
        lines.append(f"Q             choose \"{quit_label}\"")
    else:
        lines.append("Q             back, without choosing")
    lines.append("Ctrl-C        abandon the whole run")
    return lines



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
        elif key == "ESC":
            out.write("\n")
            out.flush()
            raise Cancelled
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
