#!/usr/bin/env python3
"""Verify requirements.lock pins every direct runtime requirement from requirements.txt.

The lock is the fully resolved closure for production (Python 3.14). This guard catches drift
when a package is added/changed in requirements.txt without regenerating the lock.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_LINE = re.compile(r"^([A-Za-z0-9_.-]+)(?:\[[^\]]*\])?==([^\s;]+)")


def _normalise(name: str) -> str:
    return name.strip().lower().replace("_", "-")


def parse_pins(path: Path) -> dict[str, set[str]]:
    pins: dict[str, set[str]] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", "-")):
            continue
        match = _LINE.match(line)
        if match:
            pins.setdefault(_normalise(match.group(1)), set()).add(match.group(2))
    return pins


def check(requirements: Path, lock: Path) -> list[str]:
    direct = parse_pins(requirements)
    locked = parse_pins(lock)
    problems: list[str] = []
    for name, versions in sorted(direct.items()):
        if name not in locked:
            problems.append(f"{name} is in requirements.txt but missing from requirements.lock")
        elif not (versions & locked[name]):
            problems.append(
                f"{name} pinned to {sorted(versions)} in requirements.txt but "
                f"{sorted(locked[name])} in requirements.lock")
    return problems


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    requirements = Path(args[0]) if len(args) > 0 else ROOT / "requirements.txt"
    lock = Path(args[1]) if len(args) > 1 else ROOT / "requirements.lock"
    problems = check(requirements, lock)
    for problem in problems:
        print(f"lock drift: {problem}", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
