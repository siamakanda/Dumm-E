"""Read trunk names per carrier from the switch JSON API -> data/trunks.csv + carriers.csv

Examples
  python scrape_trunks.py
"""
import argparse
import csv

import config
from portal import Portal

TRUNK_FIELDS = ["carrier_id", "carrier_name", "trunk_id", "trunk_name", "prefix", "status", "cost_deck"]
CARRIER_FIELDS = ["carrier_id", "carrier_name"]


def main() -> int:
    parser = argparse.ArgumentParser(description="Scrape carriers + trunks from the switch JSON API.")
    parser.add_argument("--out", default=str(config.DATA_DIR / "trunks.csv"))
    parser.add_argument("--carriers-out", default=str(config.DATA_DIR / "carriers.csv"))
    args = parser.parse_args()

    with Portal() as portal:
        rows = portal.scan_trunks()
        carriers = [{"carrier_id": c["id"], "carrier_name": c["name"]} for c in portal.list_carriers()]

    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    with open(args.out, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=TRUNK_FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    with open(args.carriers_out, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=CARRIER_FIELDS)
        writer.writeheader()
        writer.writerows(carriers)
    print(f"Wrote {len(rows)} trunks to {args.out} ({len(carriers)} carriers)")
    print(f"Wrote {len(carriers)} carriers to {args.carriers_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
