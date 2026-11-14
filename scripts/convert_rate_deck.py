#!/usr/bin/env python3
"""Convert a carrier rate-deck CSV into SwitchPortal's import CSV format.

Target (switch) columns:
    Prefix, Destination, Inter Rate, Intra Rate, Indeterminate Rate,
    Connect Fee, Init Duration, Increment, Grace Time

Steps:
  1. Parse carrier / trunk / effective-date from the filename.
  2. Map the carrier's columns to switch columns (rules for known carriers,
     then keyword matching, then DeepSeek if DEEPSEEK_API_KEY is set).
  3. Normalize prefixes: NANP 6-digit NPA-NXX -> "1" + NPA-NXX (7 digits).
  4. Fill missing columns with defaults (Indeterminate Rate = Inter Rate, etc.).

Usage:
    python convert_rate_deck.py InstaCall_ICRA_23599_E20261113_USA_ExtDom.csv
    python convert_rate_deck.py BLC_Silver_Q4_2026_11_12.csv --trunk Silver
    python convert_rate_deck.py file.csv --carrier X --trunk Y --date 11/14/2026
"""

import argparse
import csv
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path

import requests

SWITCH_HEADER = [
    "Prefix", "Destination", "Inter Rate", "Intra Rate",
    "Indeterminate Rate", "Connect Fee", "Init Duration",
    "Increment", "Grace Time",
]

# Static defaults for columns the carrier does not provide.
DEFAULTS = {
    "Destination": "NANPA",
    "Connect Fee": "0.000000",
    "Init Duration": "12",
    "Increment": "6",
    "Grace Time": "0",
}

# Explicit header names per known carrier (matched case/whitespace-insensitively).
KNOWN = {
    "instacall": {
        "Prefix": "npanxx",
        "Inter Rate": "inter",
        "Intra Rate": "intra",
    },
    "blc": {
        "Prefix": "1npanxx",
        "Inter Rate": "interstate rate",
        "Intra Rate": "intrastate rate",
    },
}

# Keyword hints for the generic fallback.
KEYWORDS = {
    "Prefix": ["prefix", "npanxx", "npa", "nxx"],
    "Destination": ["dest", "destination"],
    "Inter Rate": ["interstate", "inter"],
    "Intra Rate": ["intrastate", "intra"],
    "Indeterminate Rate": ["indeterminate", "indet"],
    "Connect Fee": ["connect", "fee"],
    "Init Duration": ["init", "duration"],
    "Increment": ["increment", "incr"],
    "Grace Time": ["grace"],
}

DEEPSEEK_URL = "https://api.deepseek.com/chat/completions"
DEEPSEEK_MODEL = "deepseek-chat"


def norm(value):
    return re.sub(r"[^a-z0-9]+", "", str(value).lower())


def parse_filename(path):
    """Extract (carrier, trunk, effective_date) from the filename."""
    stem = Path(path).stem
    parts = [p for p in re.split(r"[_\- ]+", stem) if p]
    carrier = parts[0] if parts else ""
    trunk = parts[1] if len(parts) > 1 else ""

    date = None
    m = re.search(r"E(\d{8})", stem)  # E20261113
    if m:
        date = datetime.strptime(m.group(1), "%Y%m%d").strftime("%m/%d/%Y")
    m = re.search(r"(\d{4})[_\-. ](\d{1,2})[_\-. ](\d{1,2})", stem)  # 2026_11_12
    if not date and m:
        date = f"{int(m.group(2))}/{int(m.group(3))}/{m.group(1)}"
    m = re.search(r"(\d{1,2})[_\-. ](\d{1,2})[_\-. ](\d{4})", stem)  # 11_06_2026
    if not date and m:
        date = f"{m.group(1)}/{m.group(2)}/{m.group(3)}"
    return carrier, trunk, date or ""


def keyword_match(headers, switch_col):
    if switch_col == "Inter Rate":
        for header in headers:
            nh = norm(header)
            if "inter" in nh and "intra" not in nh:
                return header
        return None
    if switch_col == "Intra Rate":
        for header in headers:
            if "intra" in norm(header):
                return header
        return None
    for header in headers:
        nh = norm(header)
        for kw in KEYWORDS.get(switch_col, []):
            if kw == nh or nh.startswith(kw) or kw in nh:
                return header
    return None


def map_columns(headers, carrier):
    """Return {switch_col: carrier_header} for columns present in the CSV."""
    mapping = {}
    known = KNOWN.get(carrier.lower(), {})
    for switch_col in SWITCH_HEADER:
        found = None
        if switch_col in known:
            target = norm(known[switch_col])
            for header in headers:
                if norm(header) == target:
                    found = header
                    break
        if found is None:
            found = keyword_match(headers, switch_col)
        if found is not None:
            mapping[switch_col] = found
    return mapping


def deepseek_map(headers):
    """Ask DeepSeek to map unknown carrier headers to switch columns."""
    key = os.environ.get("DEEPSEEK_API_KEY")
    if not key:
        return {}
    prompt = (
        "You are mapping a telecom carrier rate-deck CSV to a switch format.\n"
        "Carrier CSV columns: " + json.dumps(headers) + "\n"
        "Switch target columns: " + json.dumps(SWITCH_HEADER) + "\n"
        "Return ONLY a JSON object mapping each switch column to the matching "
        "carrier column name, or null when no column matches. "
        "Prefix may be named npanxx/prefix/npa. "
        "Inter/intra are the inter/intrastate per-minute rates."
    )
    try:
        resp = requests.post(
            DEEPSEEK_URL,
            headers={"Authorization": "Bearer " + key},
            json={
                "model": DEEPSEEK_MODEL,
                "messages": [{"role": "user", "content": prompt}],
                "response_format": {"type": "json_object"},
                "temperature": 0,
            },
            timeout=60,
        )
        data = resp.json()
        content = data["choices"][0]["message"]["content"]
        result = json.loads(content)
        return {k: v for k, v in result.items() if v}
    except Exception as exc:
        print("DeepSeek mapping failed:", exc, file=sys.stderr)
        return {}


def normalize_prefix(value, country_code):
    value = str(value).strip()
    if country_code and value.isdigit() and len(value) == 6:
        return country_code + value
    return value


def convert_row(row, mapping, country_code):
    out = {}
    for switch_col in SWITCH_HEADER:
        source = mapping.get(switch_col)
        if source and source in row:
            out[switch_col] = row[source]
        else:
            out[switch_col] = DEFAULTS.get(switch_col, "")
    # Indeterminate Rate defaults to the Inter Rate when not provided.
    if mapping.get("Indeterminate Rate") is None:
        out["Indeterminate Rate"] = out["Inter Rate"]
    out["Prefix"] = normalize_prefix(out["Prefix"], country_code)
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", help="Carrier CSV file to convert.")
    parser.add_argument("--carrier", help="Override the carrier name.")
    parser.add_argument("--trunk", help="Override the trunk name.")
    parser.add_argument("--date", help="Override the effective date (MM/DD/YYYY).")
    parser.add_argument("--output", help="Output CSV path.")
    parser.add_argument("--country-code", default="1",
                        help="Prepended to 6-digit prefixes (default: 1).")
    parser.add_argument("--no-llm", action="store_true",
                        help="Disable the DeepSeek fallback for unknown carriers.")
    args = parser.parse_args()

    carrier, trunk, date = parse_filename(args.input)
    carrier = args.carrier or carrier
    trunk = args.trunk or trunk
    date = args.date or date

    with open(args.input, newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        headers = reader.fieldnames or []
        rows = [row for row in reader if any(row.values())]

    mapping = map_columns(headers, carrier)

    missing = [c for c in ("Prefix", "Inter Rate", "Intra Rate") if c not in mapping]
    if missing and not args.no_llm:
        llm = deepseek_map(headers)
        for col in missing:
            if col in llm and llm[col] in headers:
                mapping[col] = llm[col]

    if "Prefix" not in mapping:
        print("Could not identify the prefix column.", file=sys.stderr)
        raise SystemExit(1)

    out_name = args.output or (
        f"{carrier}_{trunk}_TRUNK_{date.replace('/', '_')}_rates.csv"
    ).replace(" ", "_")

    with open(out_name, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=SWITCH_HEADER)
        writer.writeheader()
        for row in rows:
            writer.writerow(convert_row(row, mapping, args.country_code))

    print("Carrier :", carrier)
    print("Trunk   :", trunk)
    print("Date    :", date)
    print("Rows    :", len(rows))
    print("Mapping :", json.dumps(mapping))
    print("Output  :", out_name)


if __name__ == "__main__":
    main()
