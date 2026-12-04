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

import requests

from assign import report_results, run_due, schedule_after_upload
from domain import MissingInput, UnknownLayout, build_deck_name
from inputs import resolve_inputs
from pipeline import convert_files
from portal import Portal
from prompting import make_ask as _make_ask
from publish import publish
from report import print_first_error, print_report
from trunks import choose_trunk
from ui import console

__all__ = ["main", "Portal", "_make_ask"]


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    console.banner("scheduled assignments" if args.run_scheduled
                   else "carrier rate deck converter")
    ask = _make_ask()

    try:
        if args.run_scheduled:
            return _run_scheduled()
        inputs = resolve_inputs(args.files)
        with Portal() as portal:
            trunk, carrier = choose_trunk(portal, args.trunk, ask)
            conversion = convert_files(
                inputs,
                billing_cycle=args.billing_cycle,
                ask=ask,
                merge=args.merge,
                effective_date=args.effective_date,
                out_dir=args.out_dir,
            )
            return _report_and_publish(portal, trunk, carrier, conversion, ask, args)
    except (MissingInput, UnknownLayout, ValueError, FileNotFoundError,
            RuntimeError, requests.RequestException) as exc:
        console.blank()
        console.error(str(exc))
        return 2


def _run_scheduled() -> int:
    """The worker entry point: assign every due deck, then report."""
    with Portal() as portal:
        results = run_due(portal)
    report_results(results)
    return 1 if any(r["status"] != "done" and not r.get("will_retry") for r in results) else 0


def _report_and_publish(portal, trunk: dict, carrier: str, conversion, ask, args) -> int:
    """Show the run log, create + upload, then offer the separate assignment step."""
    deck_name = build_deck_name(str(trunk["name"]), conversion.effective_date)
    print_report(trunk, carrier, deck_name, conversion)

    if not conversion.written_paths:
        print_first_error(conversion.issues)
        return 1

    result = publish(
        portal,
        deck_name=deck_name,
        carrier_name=carrier,
        trunk_name=str(trunk["name"]),
        conversion=conversion,
        ask=ask,
    )
    if result.exit_code != 0 or result.deck_id is None or args.no_assign:
        return result.exit_code

    schedule_after_upload(
        portal,
        deck_id=result.deck_id,
        deck_name=deck_name,
        trunk=trunk,
        effective_date=conversion.effective_date,
        ask=ask,
        assign_date=args.assign_date,
        assign_now=args.assign_now,
    )
    return 0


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
    parser.add_argument("--assign-date", help="schedule the assignment for this date, e.g. 12/01/2026")
    parser.add_argument("--assign-now", action="store_true",
                        help="assign the deck immediately after upload, no prompt")
    parser.add_argument("--no-assign", action="store_true",
                        help="stop after upload and never schedule an assignment")
    parser.add_argument("--run-scheduled", action="store_true",
                        help="worker mode: assign every due deck and exit")
    merge = parser.add_mutually_exclusive_group()
    merge.add_argument("--merge", dest="merge", action="store_true",
                       help="merge multiple files into one CSV")
    merge.add_argument("--no-merge", dest="merge", action="store_false",
                       help="keep one converted CSV per input file")
    parser.set_defaults(merge=None)
    parser.add_argument("--out-dir",
                        help="where converted CSVs are written (default inbox/converted)")
    return parser.parse_args(argv)


if __name__ == "__main__":
    raise SystemExit(main())
