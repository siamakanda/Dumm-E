#!/usr/bin/env python3
"""Login to SwitchPortal and create a rate deck, capturing the API response.

Reads credentials from the .env file next to this script (expected format
KEY:"value", e.g. PORTAL_USERNAME:"Siam").

Usage:
    python switchportal_rate_deck.py --carrier BTCL --trunk TNT --date 11/14/2026
    python switchportal_rate_deck.py --name "BTCL TNT 11/14/2026"

The rate-deck name follows: [Carrier Name] [Trunk Name] [Date MM/DD/YYYY].
On success, the returned data (id, name, reload_pushed) is appended to
rate_decks.jsonl for further processing.
"""

import argparse
import json
import os
from datetime import datetime, timezone
from pathlib import Path

import requests

BASE_URL = "https://switchportal.instacall.digital"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/157.0.0.0 Safari/537.36"
)


def load_env():
    """Load KEY:"value" pairs from the .env file beside this script."""
    env_path = Path(__file__).resolve().parent / ".env"
    creds = {}
    for line in env_path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if ":" in line:
            key, value = line.split(":", 1)
        elif "=" in line:
            key, value = line.split("=", 1)
        else:
            continue
        creds[key.strip()] = value.strip().strip('"').strip("'")
    return creds


def login(session, username, password):
    response = session.post(
        BASE_URL + "/api/admin/v1/session/login",
        json={"username": username, "password": password},
        timeout=30,
    )
    if response.status_code != 200:
        print("Login failed:", response.status_code, response.text)
        raise SystemExit(1)
    return response.json()


def create_rate_deck(session, name, deck_type, currency, mode, enabled, lrn_billing):
    payload = {
        "name": name,
        "type": deck_type,
        "currency": currency,
        "mode": mode,
        "description": name,
        "enabled": enabled,
        "lrn_billing": lrn_billing,
    }
    return session.post(BASE_URL + "/api/admin/v1/rate-decks", json=payload, timeout=30)


def store_result(record, output_path):
    """Append a JSON line to the results file for later processing."""
    path = Path(output_path)
    if not path.is_absolute():
        path = Path(__file__).resolve().parent / path
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\n")
    return path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--name", help="Full rate-deck name (overrides carrier/trunk/date).")
    parser.add_argument("--carrier", default="BTCL", help="Carrier name segment.")
    parser.add_argument("--trunk", default="TNT", help="Trunk name segment.")
    parser.add_argument("--date", default=datetime.now().strftime("%m/%d/%Y"))
    parser.add_argument("--type", dest="deck_type", default="carrier")
    parser.add_argument("--currency", default="USD")
    parser.add_argument("--mode", default="npanxx")
    parser.add_argument("--disabled", dest="enabled", action="store_false",
                        default=True, help="Create the deck disabled (default: enabled).")
    parser.add_argument("--no-lrn-billing", dest="lrn_billing", action="store_false",
                        default=True)
    parser.add_argument("--dry-run", action="store_true",
                        help="Print the request without sending it.")
    parser.add_argument("--output", default="rate_decks.jsonl",
                        help="JSONL file to append the result to (default: rate_decks.jsonl).")
    args = parser.parse_args()

    creds = load_env()
    username = creds.get("PORTAL_USERNAME") or os.environ.get("PORTAL_USERNAME")
    password = creds.get("PORTAL_PASSWORD") or os.environ.get("PORTAL_PASSWORD")
    if not username or not password:
        print("Missing PORTAL_USERNAME / PORTAL_PASSWORD in .env")
        raise SystemExit(1)

    name = args.name or f"{args.carrier} {args.trunk} {args.date}"

    session = requests.Session()
    session.headers.update({
        "accept": "application/json",
        "content-type": "application/json",
        "user-agent": UA,
        "origin": BASE_URL,
    })

    print("== Login ==")
    user = login(session, username, password)
    print(f"logged in as {user.get('name')} <{user.get('email')}>")

    print("\n== Create rate deck ==")
    print("name:", name)
    print("endpoint: POST", BASE_URL + "/api/admin/v1/rate-decks")

    if args.dry_run:
        print("[dry-run] not sending the request")
        return 0

    response = create_rate_deck(
        session, name, args.deck_type, args.currency, args.mode,
        args.enabled, args.lrn_billing,
    )

    print("\n== Response ==")
    print("status:", response.status_code)
    print("content-type:", response.headers.get("content-type"))
    try:
        data = response.json()
        print(json.dumps(data, indent=2))
    except ValueError:
        data = {"raw": response.text}
        print(response.text)

    if response.status_code == 201:
        record = {
            "stored_at": datetime.now(timezone.utc).isoformat(),
            "request": {
                "name": name,
                "type": args.deck_type,
                "currency": args.currency,
                "mode": args.mode,
                "enabled": args.enabled,
                "lrn_billing": args.lrn_billing,
            },
            "response": data,
        }
        output_path = store_result(record, args.output)
        print("\nStored:", output_path)

    return 0 if response.status_code == 201 else 1


if __name__ == "__main__":
    raise SystemExit(main())
