"""Deciding which carrier files a run works on: the named ones, or the drop folder."""
from __future__ import annotations

from pathlib import Path

import config
from ui import console

# .xls is intentionally not here: it needs xlrd, which is not a dependency. Accepting a suffix we
# cannot read would fail deep inside pandas instead of at the door with a clear message.
INPUT_SUFFIXES = (".csv", ".xlsx", ".zip")


def scan_folder(folder: Path) -> list[Path]:
    """Every rate-deck file directly inside ``folder``, sorted for a stable run log."""
    folder = Path(folder)
    if not folder.is_dir():
        return []
    return sorted(
        p for p in folder.iterdir()
        if p.is_file() and p.suffix.lower() in INPUT_SUFFIXES
        and not p.name.startswith("._")       # macOS AppleDouble metadata, not a deck
    )


def resolve_inputs(files: list[str]) -> list[Path]:
    """Named files when given, otherwise every deck in the inbox drop folder."""
    if files:
        paths = [Path(f) for f in files]
        missing = [str(p) for p in paths if not p.is_file()]
        if missing:
            raise FileNotFoundError(f"file not found: {', '.join(missing)}")
        return paths

    # No files given: use the drop folder, so a double-click never asks for a path.
    inbox = Path(config.INBOX_DIR)
    paths = scan_folder(inbox)
    if not paths:
        raise FileNotFoundError(
            f"no rate deck files in {inbox}\n"
            f"put your CSV / XLSX / ZIP there and run again"
        )
    console.section("Inbox")
    console.field("Folder", console.bold(str(inbox)))
    console.field("Files", f"{len(paths)} found")
    for path in paths:
        console.bullet(path.name)
    return paths
