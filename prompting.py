"""Interactive prompting: one place that decides what "no human available" means."""
from __future__ import annotations

import sys
from typing import Callable

from domain import MissingInput
from ui import console

Ask = Callable[[str], str]


def make_ask() -> Ask:
    """Return a prompt function; fail loudly instead of hanging when not interactive."""
    def ask(question: str) -> str:
        if not sys.stdin or not sys.stdin.isatty():
            raise MissingInput(f"{question} - not interactive; pass the matching flag")
        try:
            return input(f"\n  {console.cyan('?')} {console.bold(question)} "
                         f"{console.dim('>')} ").strip()
        except EOFError:
            raise MissingInput(f"{question} - no input available; pass the matching flag")

    return ask


def ask_required(ask, question: str) -> str:
    """Ask, or raise when the caller has no prompt function at all (unit tests, flags)."""
    if ask is None:
        raise MissingInput(f"{question} - pass the matching flag when running non-interactively")
    return ask(question)
