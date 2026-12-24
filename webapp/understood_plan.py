"""Pure parsing/merging rules for the Understood (inputs) save form.

Extracted from the upload route handler so the validation and field extraction can be tested
without HTTP or a database.
"""
from __future__ import annotations

import dates
from domain import parse_billing_cycle


def _flag(value) -> int:
    return 1 if str(value or "").strip().lower() in ("1", "on", "true", "yes") else 0


def parse_understood_submission(
    job: dict,
    chosen_trunk: dict | None,
    *,
    trunk_id: str,
    effective_date: str,
    billing_cycle: str,
    confirm_billing_cycle: str,
    merge_files: str,
) -> dict:
    """Validate submitted inputs for an editable job and normalize the stored values."""
    errors: list[str] = []
    if chosen_trunk is None:
        errors.append("Choose a trunk from the list.")
    new_trunk_id = int(trunk_id) if chosen_trunk else job["trunk_id"]
    date_value = job["effective_date"]
    date_text = str(effective_date).strip()
    if date_text:
        try:
            date_value = dates.to_iso(date_text)
        except ValueError:
            errors.append("effective date must be a valid date (e.g. 2026-11-14)")
    else:
        date_value = None
    cycle_value = job["billing_cycle"]
    cycle_text = str(billing_cycle).strip()
    if cycle_text:
        try:
            parse_billing_cycle(cycle_text)
            cycle_value = cycle_text
        except ValueError:
            errors.append("billing cycle must look like 12/6")
    confirmed = _flag(confirm_billing_cycle)
    merge_flag = _flag(merge_files)
    return {
        "errors": errors,
        "values": {"trunk_id": trunk_id, "effective_date": effective_date,
                   "billing_cycle": billing_cycle,
                   "confirm_billing_cycle": confirmed,
                   "merge_files": merge_flag},
        "new_trunk_id": new_trunk_id,
        "date_value": date_value,
        "date_text": date_text,
        "cycle_value": cycle_value,
        "cycle_text": cycle_text,
        "confirmed": confirmed,
        "merge_flag": merge_flag,
    }


def merge_extracted_fields(
    extracted: list[dict],
    *,
    trunk_name: str,
    carrier_name: str | None,
    date_value: str | None,
    cycle_value: str | None,
    cycle_text: str,
) -> list[dict]:
    """Apply operator edits to the extracted field list, filling missing date/cycle entries."""
    if not extracted:
        extracted = [
            {"field": "carrier", "value": carrier_name or "", "source": "trunk_default",
             "confidence": 0.9 if carrier_name else 0.0},
            {"field": "trunk", "value": trunk_name, "source": "operator",
             "confidence": 1.0},
        ]
    fields_seen = set()
    for record in extracted:
        field = record.get("field")
        fields_seen.add(field)
        if field == "trunk":
            record.update(value=trunk_name, source="operator", confidence=1.0)
        elif field == "carrier" and carrier_name:
            record.update(value=carrier_name, source="trunk_default", confidence=0.9)
        elif field == "effective_date":
            record.update(value=date_value or "",
                          source="operator" if date_value else "missing",
                          confidence=1.0 if date_value else 0.0)
        elif field == "billing_cycle":
            record.update(value=cycle_value or "",
                          source="operator" if cycle_text else "missing",
                          confidence=1.0 if cycle_value else 0.0)
    if "effective_date" not in fields_seen:
        extracted.append({"field": "effective_date", "value": date_value or "",
                          "source": "operator" if date_value else "missing",
                          "confidence": 1.0 if date_value else 0.0})
    if "billing_cycle" not in fields_seen:
        extracted.append({"field": "billing_cycle", "value": cycle_value or "",
                          "source": "operator" if cycle_text else "missing",
                          "confidence": 1.0 if cycle_value else 0.0})
    return extracted
