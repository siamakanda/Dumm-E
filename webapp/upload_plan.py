"""Pure upload-form parsing and filename-hint fallback for the upload route."""
from __future__ import annotations

import dates
from domain import parse_billing_cycle


def _truthy(value) -> bool:
    return str(value or "").strip().lower() in ("1", "on", "true", "yes")


def plan_upload_submission(
    *,
    has_trunk: bool,
    selected_names: list[str],
    pending_files: list[str] | None,
    token: str,
    trunk_id: str = "",
    effective_date: str,
    effective_date_source: str,
    billing_cycle: str,
    merge_files: str,
    confirm_duplicate: str,
) -> dict:
    """Validate the upload form fields and derive the effective date/cycle/merge values.

    ``pending_files`` is ``None`` when no staged upload token matched, otherwise the original
    names of the files waiting on duplicate confirmation.
    """
    errors: list[str] = []
    if not has_trunk:
        errors.append("Choose a trunk from the list.")
    if not selected_names and pending_files is None:
        if token:
            errors.append("Upload confirmation expired — choose the files again.")
        else:
            errors.append("Choose at least one CSV, XLSX or ZIP file.")
    date_text = str(effective_date or "").strip()
    date_source = ("filename_hint"
                   if str(effective_date_source or "").strip().lower()
                   in ("filename", "filename_hint") else "operator")
    if not date_text and (selected_names or pending_files is not None):
        # Fallback when the browser did not prefill: derive a filename hint server-side too.
        names = selected_names if selected_names else (pending_files or [])
        for name in names:
            hint = dates.date_from_filename(name)
            if hint:
                date_text = hint
                date_source = "filename_hint"
                break
    date_value = None
    if date_text:
        try:
            date_value = dates.to_iso(date_text)
        except ValueError:
            errors.append("effective date must be a valid date (e.g. 2026-11-14)")
    else:
        date_source = "operator"
    cycle_text = str(billing_cycle or "").strip()
    if cycle_text:
        try:
            parse_billing_cycle(cycle_text)
        except ValueError:
            errors.append("billing cycle must look like 12/6")
    merge_flag = _truthy(merge_files)
    confirmed = 1 if cycle_text else 0
    return {
        "errors": errors,
        "date_text": date_text,
        "date_source": date_source,
        "date_value": date_value,
        "cycle_text": cycle_text,
        "merge_flag": merge_flag,
        "confirmed": confirmed,
        "confirmed_dup": _truthy(confirm_duplicate),
        "form_values": {
            "trunk_id": trunk_id,
            "effective_date": date_text,
            "effective_date_source": date_source if date_value else "",
            "billing_cycle": billing_cycle,
            "confirm_billing_cycle": bool(confirmed),
            "merge_files": merge_flag,
        },
    }
