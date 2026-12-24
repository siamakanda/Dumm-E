"""Column-mapping page/preview context: parse submitted mapping and sample source rows."""
from __future__ import annotations

import json
from decimal import Decimal, InvalidOperation
from pathlib import Path

import db
import jobs
import learning
from cleaner import read_clean
from mapper import resolve_columns


def _parse_mapping(source) -> tuple[dict, dict, list[str]]:
    errors: list[str] = []
    column_map: dict[str, str | None] = {}
    for target in learning.MAPPING_TARGETS:
        value = str(source.get(f"map_{target}") or "").strip()
        column_map[target] = value or None
    missing = [target for target in learning.REQUIRED_TARGETS if not column_map.get(target)]
    if missing:
        errors.append(f"Map the required target(s): {', '.join(missing)}.")
    transforms: dict = {}
    if str(source.get("strip_currency") or "").strip().lower() in ("1", "on", "true", "yes"):
        transforms["strip_currency"] = True
    rate_scale = str(source.get("rate_scale") or "").strip()
    if rate_scale:
        try:
            factor = Decimal(rate_scale)
            if not factor.is_finite() or factor <= 0:
                raise InvalidOperation
            transforms["rate_scale"] = rate_scale
        except (InvalidOperation, ValueError):
            errors.append("rate scale must be a positive number.")
    return column_map, transforms, errors


def _source_preview(job_id: int) -> tuple[list[str], list[list[str]], str | None]:
    conn = db.connect()
    try:
        files = jobs.list_files(job_id, conn=conn)
    finally:
        conn.close()
    original = next((f for f in files if f["role"] == "original"), None)
    if original is None:
        return [], [], "this job has no original file to read"
    try:
        frame = read_clean(Path(original["path"]))
    except Exception as exc:  # noqa: BLE001 - show the message instead of crashing
        return [], [], f"could not read the source file: {exc}"
    headers = [str(header) for header in frame.columns]
    sample = frame.head(10).astype("string").fillna("")
    rows = [[str(cell) for cell in row] for row in sample.itertuples(index=False, name=None)]
    return headers, rows, None


def _mapping_context(job_id: int, *, errors=None, values=None) -> dict:
    from webapp.routes.job_context import _context

    context = _context(job_id, errors=errors, active_tab="mapping")
    context["show_mapping"] = True
    job = context["job"]
    headers, sample_rows, read_error = _source_preview(job_id)
    all_errors = list(errors or [])
    if read_error:
        all_errors.append(read_error)
    transform_values = job.get("transforms_json")
    transforms: dict = {}
    if transform_values:
        try:
            transforms = json.loads(transform_values) or {}
        except ValueError:
            transforms = {}
    column_map: dict = {}
    if job.get("column_map_json"):
        try:
            column_map = json.loads(job["column_map_json"]) or {}
        except ValueError:
            column_map = {}
    if not column_map and headers:
        trunk = context.get("trunk")
        profile = learning.get_active_profile(
            trunk.get("carrier_id") if trunk else None, headers)
        if profile:
            column_map = profile.get("column_map") or {}
            transforms = profile.get("transforms") or transforms
        else:
            global_profile = learning.get_global_profile(headers)
            global_map = learning.resolve_global_mapping(headers)
            if global_profile:
                column_map = global_profile.get("column_map") or {}
            elif global_map:
                column_map = global_map
    if not column_map and headers:
        resolved = resolve_columns(headers)
        column_map = {target: (headers[resolved[target]]
                               if target in resolved and resolved[target] < len(headers)
                               else None)
                      for target in learning.MAPPING_TARGETS}
    if values:
        column_map = values.get("column_map") or column_map
        transforms = values.get("transforms") or transforms
    context.update({
        "headers": headers,
        "sample_rows": sample_rows,
        "map_values": {target: column_map.get(target) or ""
                       for target in learning.MAPPING_TARGETS},
        "targets": learning.MAPPING_TARGETS,
        "required_targets": learning.REQUIRED_TARGETS,
        "strip_currency": bool(transforms.get("strip_currency")),
        "rate_scale": str(transforms.get("rate_scale") or ""),
        "carrier_id": context["trunk"].get("carrier_id") if context.get("trunk") else None,
        "errors": all_errors,
    })
    return context

