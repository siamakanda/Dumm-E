#!/usr/bin/env python3
"""Explore the SwitchPortal (instacall.digital) admin API.

Focuses on the /api/admin/v1/rate-decks endpoint. Everything here is
READ-ONLY (HTTP GET) unless you explicitly run with --show-create-example,
which only prints an equivalent POST request without sending it.

Usage (cmd):
    set SWITCHPORTAL_COOKIE=<paste the Cookie header value here>
    python explore_switchportal_api.py

Usage (PowerShell):
    $env:SWITCHPORTAL_COOKIE = "<paste the Cookie header value here>"
    python explore_switchportal_api.py

Only the "__Host-nx_adm=..." part of the cookie is needed for the API; the
"crisp-client/..." part is for the chat widget and can be dropped.

The cookie is a session secret - never commit it or share it.
"""

import argparse
import json
import os
import sys
from urllib.parse import urljoin

import requests

DEFAULT_BASE_URL = "https://switchportal.instacall.digital"
RATE_DECKS_PATH = "/api/admin/v1/rate-decks"

# Common locations where NestJS / FastAPI / Express publish an OpenAPI spec.
SPEC_PATHS = [
    "/api/admin/v1/openapi.json",
    "/api/admin/v1/docs-json",
    "/api/admin/v1/api-json",
    "/api/admin/v1/docs/json",
    "/api/docs-json",
    "/api/docs/json",
    "/api-json",
    "/openapi.json",
    "/swagger.json",
    "/api/swagger.json",
    "/v3/api-docs",
]

# What each field in the create-rate-deck payload means.
RATE_DECK_FIELDS = {
    "name": "Human-readable deck name (e.g. 'BTCL TNT 11/14/2026').",
    "type": "Deck category; 'carrier' = rates charged by an upstream carrier.",
    "currency": "ISO-4217 currency code for every rate in the deck, e.g. 'USD'.",
    "mode": "Dial-prefix table granularity. 'npanxx' = NPA-NXX (6-digit) prefix "
            "pairs under the North American Numbering Plan.",
    "description": "Free-text description of the deck.",
    "enabled": "Whether the deck is active and usable for routing/billing.",
    "lrn_billing": "When true, billing keys off LRN (Local Routing Number) "
                   "lookups rather than the dialed number.",
}

CHROME_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/157.0.0.0 Safari/537.36"
)

EXAMPLE_PAYLOAD = {
    "name": "BTCL TNT 11/14/2026",
    "type": "carrier",
    "currency": "USD",
    "mode": "npanxx",
    "description": "BTCL TNT 11/14/2026",
    "enabled": True,
    "lrn_billing": True,
}


def build_session(base_url, cookie):
    session = requests.Session()
    session.headers.update({
        "accept": "application/json",
        "user-agent": CHROME_UA,
        "origin": base_url,
    })
    if cookie:
        session.headers["cookie"] = cookie
    return session


def looks_like_spec(data):
    return isinstance(data, dict) and (
        "paths" in data or "openapi" in data or "swagger" in data
    )


def discover_openapi_spec(session, base_url):
    for path in SPEC_PATHS:
        url = urljoin(base_url, path)
        try:
            response = session.get(url, timeout=15)
        except requests.RequestException:
            continue
        if response.status_code != 200:
            continue
        try:
            data = response.json()
        except ValueError:
            continue
        if looks_like_spec(data):
            return url, data
    return None, None


def summarize_spec(spec):
    endpoints = []
    for path, methods in spec.get("paths", {}).items():
        if not isinstance(methods, dict):
            continue
        for method, operation in methods.items():
            if method not in ("get", "post", "put", "patch", "delete"):
                continue
            summary = operation.get("summary", "") if isinstance(operation, dict) else ""
            endpoints.append((method.upper(), path, summary))
    return endpoints


def explain_payload():
    print("\n[1] Understanding the rate-deck create request")
    print("    Endpoint : POST", urljoin(DEFAULT_BASE_URL, RATE_DECKS_PATH))
    print("    Payload fields:")
    for key, value in EXAMPLE_PAYLOAD.items():
        print(f"      {key:<11} = {value!r:<10} -> {RATE_DECK_FIELDS[key]}")


def discover_spec(session, base_url):
    print("\n[2] Discovering the OpenAPI spec ...")
    spec_url, spec = discover_openapi_spec(session, base_url)
    if spec_url:
        print("    Found spec at:", spec_url)
        endpoints = summarize_spec(spec)
        print(f"    {len(endpoints)} operations documented.")
        for method, path, summary in endpoints:
            if "rate" in path.lower() or "rate" in summary.lower():
                print(f"      {method:<6} {path}  {summary}")
    else:
        print("    No OpenAPI spec found at the tried locations.")
    return spec


def list_rate_decks(session, base_url):
    print("\n[3] Listing existing rate decks (GET) ...")
    url = urljoin(base_url, RATE_DECKS_PATH)
    try:
        response = session.get(url, timeout=30)
    except requests.RequestException as exc:
        print("    Request failed:", exc)
        sys.exit(1)

    print("    HTTP", response.status_code)
    if response.status_code != 200:
        print("    Response body:", response.text[:500])
        return

    data = response.json()
    items = []
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        print("    Top-level keys:", list(data.keys()))
        for key in ("data", "items", "results", "rateDecks", "rate_decks"):
            if isinstance(data.get(key), list):
                items = data[key]
                break

    print("    Count:", len(items) if isinstance(items, list) else "n/a")
    for deck in (items[:5] if isinstance(items, list) else []):
        keep = ("id", "name", "type", "currency", "mode", "enabled")
        print("     -", {k: deck.get(k) for k in keep if k in deck})


def get_one_deck(session, base_url, deck_id):
    print(f"\n[4] Fetching rate deck {deck_id} ...")
    url = urljoin(base_url, f"{RATE_DECKS_PATH}/{deck_id}")
    try:
        response = session.get(url, timeout=30)
    except requests.RequestException as exc:
        print("    Request failed:", exc)
        sys.exit(1)

    print("    HTTP", response.status_code)
    if response.status_code == 200:
        print(json.dumps(response.json(), indent=2))
    else:
        print("    Response body:", response.text[:500])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument("--cookie", default=os.environ.get("SWITCHPORTAL_COOKIE"))
    parser.add_argument("--get-deck", metavar="ID", help="Fetch one rate deck by id.")
    parser.add_argument(
        "--show-create-example",
        action="store_true",
        help="Print the equivalent Python POST request (does not send it).",
    )
    args = parser.parse_args()

    if not args.cookie:
        print("No cookie provided. Set SWITCHPORTAL_COOKIE or pass --cookie.")
        print("The API is authenticated, so live requests will likely 401 without it.")
        print("Continuing anyway so you can see what the script does.\n")

    session = build_session(args.base_url, args.cookie)

    print("=" * 70)
    print("SwitchPortal Admin API explorer")
    print("Base URL:", args.base_url)
    print("=" * 70)

    explain_payload()
    discover_spec(session, args.base_url)
    list_rate_decks(session, args.base_url)

    if args.get_deck:
        get_one_deck(session, args.base_url, args.get_deck)

    if args.show_create_example:
        print("\n[5] Equivalent Python POST (not sent)")
        print(json.dumps({
            "url": urljoin(args.base_url, RATE_DECKS_PATH),
            "method": "POST",
            "headers": {"content-type": "application/json"},
            "json": EXAMPLE_PAYLOAD,
        }, indent=2))


if __name__ == "__main__":
    main()
