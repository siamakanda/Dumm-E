"""Offline conversion pipeline: messy carrier file(s) -> validated template deck(s).

No network here. The CLI (``dumm_e.py``) supplies an ``ask`` callback for the human decisions the
workflow requires (billing cycle, effective date, merge), so this module stays unit-testable.

``convert_files`` is the public entry point; each step is a small, independently testable helper.
"""
from __future__ import annotations

import datetime as dt
from pathlib import Path

import pandas as pd

import config
import state
from cleaner import read_clean
from dates import display_date, require_date, to_date, to_iso
from domain import (
    Conversion,
    MissingInput,
    UnknownLayout,
    build_deck_name,
    needs_billing_cycle,
    parse_billing_cycle,
)
from mapper import TEMPLATE_COLUMNS, missing_required_columns, to_template
from inputs import INPUT_SUFFIXES
from prompting import ask_choice, ask_confirm, ask_prefilled
from ui import console
from validator import Issue, has_errors, validate

__all__ = [
    "INPUT_SUFFIXES", "Conversion", "MissingInput", "UnknownLayout",
    "build_deck_name", "convert_files", "needs_billing_cycle", "parse_billing_cycle",
]


def convert_files(
    paths,
    *,
    billing_cycle=None,
    ask=None,
    merge: bool | None = None,
    effective_date: str | None = None,
    out_dir=None,
    trunk_key=None,
) -> Conversion:
    """Convert one or more carrier files into the template and write the result(s)."""
    paths = [Path(p) for p in (paths or [])]
    if not paths:
        raise ValueError("no input files given")

    with console.spinner("reading rate deck(s)"):
        raw_frames = [_read_one(path, ask) for path in paths]
    trunk_config = _billing_config(raw_frames, billing_cycle, ask, trunk_key)

    with console.spinner("converting rates"):
        frames = [to_template(frame, trunk_config) for frame in raw_frames]
    frames, merged = _merge_if_needed(frames, merge, ask)

    first_issues = _validate_all(frames)
    # The date is resolved and stamped below, so a bad or missing carrier date is not fatal
    # yet. Every other error still stops the run before anything is written.
    blocking = [issue for issue in first_issues
                if issue.level == "error" and issue.code != "bad_effective_date"]
    if blocking:
        return Conversion(issues=first_issues, rows=_count(frames), merged=merged)

    partial_date_warnings = [issue for issue in first_issues
                             if issue.code == "partial_effective_date"]
    resolved = _resolve_effective_date(frames, effective_date, ask)
    frames = _stamp(frames, resolved)
    issues = partial_date_warnings + _validate_all(frames)

    # Stamping the date can invalidate a deck that validated cleanly a moment ago, so the
    # second pass must be able to stop too. Without this, a Conversion could carry both written
    # files and an error, and the caller's "did we write anything" check would publish it.
    if has_errors(issues):
        return Conversion(issues=issues, rows=_count(frames), merged=merged,
                          effective_date=resolved)

    written = _write(frames, paths, merged, out_dir)
    return Conversion(written_paths=written, issues=issues, rows=_count(frames),
                      merged=merged, effective_date=resolved,
                      preview=_preview(frames))


PREVIEW_ROWS = 5


def _preview(frames: list[pd.DataFrame], limit: int = PREVIEW_ROWS) -> list[tuple[str, ...]]:
    """The first few converted rows in template order, so the summary can show real data.

    Read column-by-column through ``TEMPLATE_COLUMNS`` rather than via ``iterrows``: every cell
    is already text, and the tuple order is then guaranteed to match the header the report prints.
    """
    rows: list[tuple[str, ...]] = []
    for frame in frames:
        take = limit - len(rows)
        if take <= 0:
            break
        head = frame.head(take)
        # A missing column still occupies its slot, so row[6]/row[7] in the report stay correct.
        columns = [head[column].astype("string").fillna("").tolist()
                   if column in head.columns else [""] * len(head)
                   for column in TEMPLATE_COLUMNS]
        for index in range(len(head)):
            rows.append(tuple(column[index] for column in columns))
    return rows


# --------------------------------------------------------------------------- #
# steps                                                                        #
# --------------------------------------------------------------------------- #
def _read_one(path: Path, ask=None) -> pd.DataFrame:
    """Read one carrier file and refuse it when the columns are not a layout we know."""
    if path.suffix.lower() not in INPUT_SUFFIXES:
        raise ValueError(f"{path.name}: unsupported file type (use CSV, XLSX or ZIP)")
    with console.spinner(f"reading {path.name}"):
        frame = read_clean(path, pick=_chooser_for(path, ask))
    headers = list(frame.columns)
    missing = missing_required_columns(headers)
    if missing:
        found = ", ".join(str(h) for h in headers) or "(no headers)"
        expected = {
            "prefix": "Prefix / Dialcode / NPANXX",
            "inter_rate": "Interstate / Inter Rate",
            "intra_rate": "Intrastate / Intra Rate",
        }
        wanted = "; ".join(expected[name] for name in missing)
        raise UnknownLayout(
            f"{path.name}: cannot find the {', '.join(missing)} column(s). "
            f"Expected one of: {wanted}. Found: {found}. "
            "Check that the first row is the header, or run interactively to choose a "
            "sheet or file.")
    return frame


def _chooser_for(path: Path, ask):
    """A chooser that asks the human, or ``None`` so ``read_clean`` stops instead of guessing."""
    if ask is None:
        return None

    def choose(what: str, candidates: list[str]) -> str:
        return ask_choice(ask, f"{path.name}: which {what}?", candidates)

    return choose


def _billing_config(frames: list[pd.DataFrame], billing_cycle, ask, trunk_key=None) -> dict:
    """Trunk config carrying the billing cycle, only when a file is missing init/increment."""
    if not any(needs_billing_cycle(frame) for frame in frames):
        return {}
    cycle = (billing_cycle if billing_cycle is not None
             else _ask_billing_cycle(ask, trunk_key))
    init, increment = parse_billing_cycle(cycle)
    return {"default_init_duration": init, "default_increment": increment}


def _ask_billing_cycle(ask, trunk_key=None) -> str:
    """Ask for the cycle, defaulting to the last one used for this trunk (one Enter).

    Each trunk remembers its own answer; a trunk with no history falls back to the last
    global value (from older runs or a no-trunk dry run), then to the built-in preset.
    The remembered value is pre-selected *and* first in the list.
    """
    remembered = _remembered_cycle(trunk_key)
    # Put the remembered cycle first and drop any duplicate of it from the presets.
    presets = [remembered] if remembered else []
    presets += [preset for preset in config.BILLING_CYCLE_PRESETS if preset != remembered]
    cycle = ask_choice(
        ask,
        "billing cycle",
        presets,
        custom_label="Custom",
        custom_default=remembered or config.DEFAULT_BILLING_CYCLE,
        validate=parse_billing_cycle,
    )
    _remember_cycle(cycle, trunk_key)
    return cycle


def _cycle_key(trunk_key) -> str:
    """The state key for a trunk's remembered cycle, or the global key without one."""
    if trunk_key in (None, ""):
        return "billing_cycle"
    return f"billing_cycle:{trunk_key}"


def _valid_cycle(value) -> str | None:
    """The trimmed cycle text if it still parses, else ``None``."""
    if not value:
        return None
    try:
        parse_billing_cycle(value)
    except ValueError:
        return None
    return str(value).strip()


def _remembered_cycle(trunk_key=None) -> str | None:
    """The last cycle the human chose for this trunk (else globally), if it still parses."""
    try:
        saved = _valid_cycle(state.get(_cycle_key(trunk_key)))
        if saved is None and trunk_key not in (None, ""):
            saved = _valid_cycle(state.get("billing_cycle"))
    except Exception:  # noqa: BLE001 - an unreadable state file must not block a run
        return None
    return saved


def _remember_cycle(cycle: str, trunk_key=None) -> None:
    """Save the chosen cycle for this trunk; best-effort, never fails a run."""
    try:
        state.set_value(_cycle_key(trunk_key), str(cycle).strip())
    except Exception:  # noqa: BLE001
        pass


def _merge_if_needed(frames: list[pd.DataFrame], merge: bool | None, ask) -> tuple[list, bool]:
    """Ask (or use the flag) whether to merge multiple files into a single deck."""
    if len(frames) <= 1:
        return frames, False
    choice = merge if merge is not None else ask_confirm(
        ask, f"merge {len(frames)} files into one CSV? (y/N)")
    if not choice:
        return frames, False
    return [pd.concat(frames, ignore_index=True)], True


def _resolve_effective_date(frames: list[pd.DataFrame], effective_date, ask) -> str:
    """The flag wins after confirmation, then the carrier's own date, then the human."""
    valid, invalid = _effective_dates(frames)

    if effective_date:
        chosen = to_iso(effective_date)
        if invalid:
            console.warn(f"the carrier file has an unparseable effective date "
                         f"({invalid[0]!r}) - using {chosen}")
        differing = [date for date in valid if date != chosen]
        if differing:
            try:
                confirmed = ask_confirm(
                    ask,
                    f"the file says effective date {', '.join(differing)} but "
                    f"--effective-date is {chosen}; use {chosen}? (y/N)",
                    default=False,
                )
            except MissingInput as exc:
                raise ValueError(
                    f"the file's effective date ({', '.join(differing)}) differs from "
                    f"--effective-date {chosen}; confirm interactively or remove the flag") from exc
            if not confirmed:
                raise ValueError(
                    f"aborted: --effective-date {chosen} was not confirmed against "
                    f"the file's date {', '.join(differing)}")
        return chosen

    if invalid:
        console.warn(f"the carrier file has an unparseable effective date "
                     f"({invalid[0]!r}) - it cannot be used")
        if len(valid) > 1:
            return _choose_date(ask, valid)
        default = valid[0] if valid else dt.date.today().strftime(config.EFFECTIVE_DATE_FORMAT)
        return _ask_for_date(ask, default)

    if len(valid) > 1:
        return _choose_date(ask, valid)
    if len(valid) == 1:
        return valid[0]
    return _ask_for_date(ask, dt.date.today().strftime(config.DECK_NAME_DATE_FORMAT))


def _effective_dates(frames: list[pd.DataFrame]) -> tuple[list[str], list[str]]:
    """Every distinct valid date (ISO) and every non-empty unusable value in the frames."""
    valid: set[str] = set()
    invalid: list[str] = []
    for frame in frames:
        if "effective_date" not in frame.columns:
            continue
        for value in frame["effective_date"]:
            text = str(value).strip()
            if not text:
                continue
            day = to_date(text)
            if day is None:
                if text not in invalid:
                    invalid.append(text)
            else:
                valid.add(day.strftime(config.EFFECTIVE_DATE_FORMAT))
    return sorted(valid), invalid


def _choose_date(ask, dates: list[str]) -> str:
    """A file/merge with several dates needs a human choice, not row 0 silently winning."""
    if ask is None:
        raise MissingInput(
            f"the file contains several effective dates ({', '.join(dates)}) - "
            "pass --effective-date")
    chosen = ask_choice(
        ask,
        f"which effective date? ({', '.join(dates)})",
        dates,
        custom_label="Other",
        custom_default=dates[0],
        validate=require_date,
    )
    return to_iso(chosen)


def _ask_for_date(ask, default: str) -> str:
    """Ask for a date, pre-filled with the best value the file or the clock offers."""
    if ask is None:
        raise MissingInput("effective date - pass --effective-date")
    shown = display_date(default) if to_date(default) else str(default)
    return to_iso(ask_prefilled(ask, "effective date", shown, validate=require_date))


def _stamp(frames: list[pd.DataFrame], effective_date: str) -> list[pd.DataFrame]:
    """Write the resolved date into every row so the file and the deck name agree."""
    for frame in frames:
        frame.loc[:, "effective_date"] = effective_date
    return frames


def _validate_all(frames: list[pd.DataFrame]) -> list[Issue]:
    issues: list[Issue] = []
    for frame in frames:
        issues.extend(validate(frame))
    return issues


def _count(frames: list[pd.DataFrame]) -> int:
    return sum(len(frame) for frame in frames)


def _write(frames, sources: list[Path], merged: bool, out_dir) -> list[Path]:
    target = Path(out_dir) if out_dir else config.CONVERTED_DIR
    target.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    used_names: set[str] = set()
    for i, frame in enumerate(frames):
        stem = f"{sources[0].stem}_merged" if merged else sources[i].stem
        name = f"{stem}.converted.csv"
        suffix = 2
        while name in used_names:
            name = f"{stem}_{suffix}.converted.csv"
            suffix += 1
        used_names.add(name)
        dest = target / name
        frame.to_csv(dest, index=False, encoding="utf-8", columns=TEMPLATE_COLUMNS)
        written.append(dest)
    return written
