"""Dumm-E: convert carrier rate decks and upload them to the switch portal.

Flow: pick file(s) from inbox/ (or the paths given) -> pick trunk -> convert to the SBC
template -> validate -> create a rate deck -> upload the converted CSV(s).

Converted files are written to inbox/converted/. The run goes straight through to upload;
only a validation error or an existing deck name stops it.
Usage:
    python dumm_e.py
    python dumm_e.py --trunk "BTCL TNT TRUNK"
    python dumm_e.py DECK1.csv DECK2.csv --trunk "BTCL TNT TRUNK"
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import requests

import config
from pipeline import (
    INPUT_SUFFIXES,
    Conversion,
    MissingInput,
    UnknownLayout,
    build_deck_name,
    convert_files,
)
from portal import Portal


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    ask = _make_ask()

    try:
        inputs = _resolve_inputs(args.files)
        with Portal() as portal:
            trunk, carrier = _choose_trunk(portal, args.trunk, ask)
            conversion = convert_files(
                inputs,
                billing_cycle=args.billing_cycle,
                ask=ask,
                merge=args.merge,
                effective_date=args.effective_date,
                out_dir=args.out_dir,
            )
            return _report_and_publish(portal, trunk, carrier, conversion, ask)
    except (MissingInput, UnknownLayout, ValueError, FileNotFoundError,
            RuntimeError, requests.RequestException) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


# --------------------------------------------------------------------------- #
# inputs & trunk selection                                                     #
# --------------------------------------------------------------------------- #
def _resolve_inputs(files: list[str]) -> list[Path]:
    if files:
        paths = [Path(f) for f in files]
        missing = [str(p) for p in paths if not p.is_file()]
        if missing:
            raise FileNotFoundError(f"file not found: {', '.join(missing)}")
        return paths

    # No files given: use the drop folder, so a double-click never asks for a path.
    inbox = Path(config.INBOX_DIR)
    paths = _scan_folder(inbox)
    if not paths:
        raise FileNotFoundError(
            f"no rate deck files in {inbox}\n"
            f"put your CSV / XLSX / ZIP there and run again"
        )
    print(f"found {len(paths)} file(s) in {inbox}:")
    for path in paths:
        print(f"  {path.name}")
    return paths


def _scan_folder(folder: Path) -> list[Path]:
    if not folder.is_dir():
        return []
    return sorted(
        p for p in folder.iterdir()
        if p.is_file() and p.suffix.lower() in INPUT_SUFFIXES
    )


def _choose_trunk(portal: Portal, wanted: str | None, ask):
    carriers = {c.get("id"): c.get("name", "") for c in portal.list_carriers()}
    trunks = [t for t in portal.list_trunks() if t.get("name")]
    if not trunks:
        raise ValueError("no trunks found on the portal")

    if wanted:
        matches = [t for t in trunks if str(t["name"]).strip().lower() == wanted.strip().lower()]
        if len(matches) == 1:
            trunk = matches[0]
            return trunk, carriers.get(trunk.get("carrier_id"), "")
        if not matches:
            raise ValueError(f"trunk '{wanted}' not found")
        # Same name on more than one carrier: fall through to the menu so a human decides.

    print("\nSelect the trunk to apply the deck to:")
    for number, trunk in enumerate(trunks, start=1):
        carrier = carriers.get(trunk.get("carrier_id"), "")
        prefix = trunk.get("tech_prefix") or ""
        print(f"  {number:>3}. {carrier} - {trunk['name']}"
              f"{f'  (prefix {prefix})' if prefix else ''}")
    choice = str(ask("trunk number")).strip()
    if not choice.isdigit() or not 1 <= int(choice) <= len(trunks):
        raise ValueError(f"invalid trunk selection: {choice!r}")
    trunk = trunks[int(choice) - 1]
    return trunk, carriers.get(trunk.get("carrier_id"), "")


# --------------------------------------------------------------------------- #
# report + publish                                                             #
# --------------------------------------------------------------------------- #
def _report_and_publish(portal: Portal, trunk: dict, carrier_name: str,
                        conversion: Conversion, ask) -> int:
    deck_name = build_deck_name(str(trunk["name"]), conversion.effective_date)
    files_desc = ", ".join(p.name for p in conversion.written_paths) or "(no files written)"

    print("\n" + "=" * 66)
    print(f"trunk        : {trunk['name']}  ({carrier_name})")
    print(f"deck name    : {deck_name or '(needs an effective date)'}")
    print(f"effective    : {conversion.effective_date or '(none)'}")
    print("use LRN      : yes  (Use LRN for billing)")
    print(f"files        : {files_desc}")
    print(f"rows         : {conversion.rows:,}{'  (merged)' if conversion.merged else ''}")
    for issue in conversion.issues:
        print(f"  {issue}")
    print("=" * 66)
    sys.stdout.flush()

    if not conversion.written_paths:
        errors = [issue for issue in conversion.issues if issue.level == "error"]
        reason = errors[0] if errors else None
        print(f"error: conversion failed - {reason or 'no files written'}", file=sys.stderr)
        print("nothing was uploaded.", file=sys.stderr)
        return 1

    existing = portal.find_deck_id(deck_name)
    if existing is not None:
        print(f"\nA deck named '{deck_name}' already exists (id {existing}).")
        answer = ask(f"upload {len(conversion.written_paths)} file(s) into it (r) or abort (a)?")
        if str(answer).strip().lower() not in ("r", "reuse"):
            print("aborted - no duplicate deck created.")
            return 0
        deck_id = existing
        created = False
    else:
        response = portal.create_rate_deck(
            deck_name,
            description=carrier_name or str(trunk["name"]),
            lrn_billing=True,
        )
        deck_id = int(response["id"])
        _store_response(response)
        created = True
        print(f"\ncreated deck {deck_id}: {response.get('name', deck_name)}  (Use LRN: yes)")

    failures = 0
    for path in conversion.written_paths:
        print(f"uploading {path.name} ...")
        result = portal.upload_rate_deck(deck_id, path)
        if result.get("ok"):
            print(f"  imported {result.get('imported', 0):,} rates (errors {result.get('errors', 0)})")
        else:
            failures += 1
            print(f"  FAILED: {result.get('error') or result.get('state') or 'unknown error'}")

    if failures:
        print("\nFinished with upload failures.")
        if created:
            _remove_orphan(portal, deck_id, deck_name)
        return 1

    print("\nDone.")
    return 0


def _remove_orphan(portal: Portal, deck_id: int, deck_name: str) -> None:
    """Delete the deck we just created when no file made it onto it."""
    try:
        if portal.delete_rate_deck(deck_id):
            print(f"removed the empty deck {deck_id} ('{deck_name}') so it is not left orphaned.")
        else:
            print(f"WARNING: deck {deck_id} ('{deck_name}') was created but is empty - "
                  f"delete it on the switch.", file=sys.stderr)
    except (RuntimeError, requests.RequestException) as exc:
        print(f"WARNING: deck {deck_id} ('{deck_name}') is empty and could not be removed: {exc}",
              file=sys.stderr)


def _store_response(response: dict) -> None:
    path = Path(config.DECK_RESPONSES)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(response, ensure_ascii=False) + "\n")


# --------------------------------------------------------------------------- #
# argument parsing & prompting                                                 #
# --------------------------------------------------------------------------- #
def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Convert carrier rate decks and upload them to the switch as a rate deck.",
        epilog="With no files given, every CSV/XLSX/ZIP in the inbox/ drop folder is used. "
               "Converted decks are written to inbox/converted/.",
    )
    parser.add_argument("files", nargs="*", help="rate deck file(s): CSV, XLSX or ZIP")
    parser.add_argument("--trunk", help="trunk name to apply the deck to (else choose from a menu)")
    parser.add_argument("--effective-date", help="effective date, e.g. 11/14/2026")
    parser.add_argument("--billing-cycle", help="init/increment, e.g. 12/6 (prompted if missing)")
    merge = parser.add_mutually_exclusive_group()
    merge.add_argument("--merge", dest="merge", action="store_true",
                       help="merge multiple files into one CSV")
    merge.add_argument("--no-merge", dest="merge", action="store_false",
                       help="keep one converted CSV per input file")
    parser.set_defaults(merge=None)
    parser.add_argument("--out-dir",
                        help="where converted CSVs are written (default inbox/converted)")
    return parser.parse_args(argv)


def _make_ask():
    """Return a prompt function; fail loudly instead of hanging when not interactive."""
    def ask(question: str) -> str:
        if not sys.stdin or not sys.stdin.isatty():
            raise MissingInput(f"{question} - not interactive; pass the matching flag")
        try:
            return input(f"{question}: ").strip()
        except EOFError:
            raise MissingInput(f"{question} - no input available; pass the matching flag")

    return ask


if __name__ == "__main__":
    raise SystemExit(main())
