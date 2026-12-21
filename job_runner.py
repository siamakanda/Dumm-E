"""Background job processing: received uploads -> converted CSV(s), findings, understood fields.

Runs in the continuous worker (no web process, no prompts). Reuses the CLI's cleaner, mapper
and validator; stores converted files under ARCHIVE_DIR and findings in the DB.
"""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import pandas as pd

import config
import dates
import db
import directory
import jobs
import learning
import timing
import uploads
from cleaner import read_clean
from domain import UnknownLayout, needs_billing_cycle, parse_billing_cycle
from mapper import (TEMPLATE_COLUMNS, missing_required_columns, resolve_columns,
                    to_template)
from validator import validate


class NeedsInput(ValueError):
    """Information only the operator can supply (e.g. several effective dates)."""


def process_job(job_id: int, *, now: str | None = None, progress=None) -> str:
    """Process a ``received`` job and return its status afterwards."""
    conn = db.connect()
    try:
        job = jobs.get_job(job_id, conn=conn)
        if job is None:
            raise LookupError(f"job {job_id} not found")
        if job["status"] != "received":
            return job["status"]
        with timing.timed("process_job", scope="job_runner", job_id=job_id):
            return _process(job, conn, now=now, progress=progress)
    finally:
        conn.close()


def _emit_progress(progress, stage: str, position=None, total=None) -> None:
    if progress is None:
        return
    try:
        progress(stage=stage, position=position, total=total)
    except Exception:  # noqa: BLE001 - UI progress must never break conversion
        pass


def _process(job: dict, conn, *, now: str | None = None, progress=None) -> str:
    job_id = job["id"]
    originals = [f for f in jobs.list_files(job_id, conn=conn) if f["role"] == "original"]
    if not originals:
        jobs.transition(job_id, "needs_input", action="needs_input",
                        failure_reason="no source files", failure_stage="processing",
                        conn=conn)
        return "needs_input"

    jobs.clear_diff(job_id, conn=conn)
    jobs.remove_files_by_role(job_id, "converted", delete_on_disk=True, conn=conn)
    jobs.replace_findings(job_id, [], conn=conn)

    trunk = directory.get_trunk(job["trunk_id"], conn=conn) if job.get("trunk_id") else None
    carrier_name = trunk.get("carrier_name") if trunk else None
    carrier_id = trunk.get("carrier_id") if trunk else None
    trunk_name = (trunk.get("name") if trunk
                  else (f"trunk {job['trunk_id']}" if job.get("trunk_id") else None))

    try:
        prepared = []
        for index, original in enumerate(originals, start=1):
            _emit_progress(progress, "converting", index - 1, len(originals))
            prepared.append(_convert_one(original, job, carrier_id=carrier_id, conn=conn))
            _emit_progress(progress, "converting", index, len(originals))
        csv_dates_before, csv_dates_invalid = _csv_dates([item["frame"] for item in prepared])
        chosen_date, date_source = _resolve_date(job, [item["frame"] for item in prepared])
        for item in prepared:
            if chosen_date:
                item["frame"].loc[:, "effective_date"] = chosen_date

        used_cycle, cycle_source = _overall_cycle(prepared, job)
        if int(job.get("merge_files") or 0) and len(prepared) > 1:
            combined = pd.concat([item["frame"] for item in prepared],
                                 ignore_index=True)
            prepared = [{
                "original": {"original_name": "merged", "path": "merged"},
                "frame": combined,
                "cycle": used_cycle,
                "cycle_source": cycle_source,
            }]
        moment = _moment(now)
        findings: list[dict] = []
        converted_rows = 0
        for index, item in enumerate(prepared, start=1):
            _emit_progress(progress, "validating", index - 1, len(prepared))
            frame = item["frame"]
            converted_rows += len(frame)
            original_name = item["original"].get("original_name") or ""
            with timing.timed("validate_write", scope="job_runner", job_id=job_id,
                              file=original_name, rows=len(frame)):
                issues = validate(frame)
                dest = _converted_path(job_id, index, item["original"], moment)
                dest.parent.mkdir(parents=True, exist_ok=True)
                frame.to_csv(dest, index=False, encoding="utf-8", columns=TEMPLATE_COLUMNS)
                file_id = jobs.add_file(
                    job_id, role="converted",
                    original_name=f"{item['original']['original_name']}.converted.csv",
                    path=str(dest), sha256="converted", size_bytes=dest.stat().st_size,
                    conn=conn)
                for issue in issues:
                    findings.append({
                        "file_id": file_id, "severity": issue.level, "code": issue.code,
                        "message": issue.message, "rows": list(issue.rows),
                    })
            _emit_progress(progress, "validating", index, len(prepared))

        if (date_source == "filename_hint" and chosen_date
                and not csv_dates_before and not csv_dates_invalid):
            findings.append({
                "file_id": None, "severity": "warn",
                "code": "filename_date_unconfirmed",
                "message": (
                    f"effective date {chosen_date} came from the filename because the file "
                    "has no date - verify it and confirm or change it on the Inputs page"),
                "rows": [],
            })
        extracted = _extracted(originals, carrier_name, trunk_name, chosen_date,
                               date_source, used_cycle, cycle_source)
        jobs.replace_findings(job_id, findings, conn=conn)
        updated = jobs.update_job_fields(
            job_id, conn=conn, effective_date=chosen_date, billing_cycle=used_cycle,
            extracted_json=extracted, converted_row_count=converted_rows,
            failure_reason=None)
        processed_hash = jobs.inputs_hash(updated, originals)
        jobs.update_job_fields(job_id, conn=conn,
                               processed_inputs_hash=processed_hash)
        jobs.transition(
            job_id, "ready_for_review", action="processed", actor="system",
            details={"files": len(originals), "rows": converted_rows,
                     "findings": len(findings)}, conn=conn)
        return "ready_for_review"
    except NeedsInput as exc:
        _cleanup_partial(job_id, conn)
        jobs.transition(job_id, "needs_input", action="needs_input",
                        failure_reason=str(exc), failure_stage="processing", conn=conn)
        return "needs_input"
    except (UnknownLayout, ValueError, OSError, KeyError) as exc:
        _cleanup_partial(job_id, conn)
        jobs.transition(job_id, "needs_input", action="needs_input",
                        failure_reason=str(exc), failure_stage="processing", conn=conn)
        return "needs_input"


def _convert_one(original: dict, job: dict, *, carrier_id=None, conn=None) -> dict:
    path = Path(original["path"])
    name = original.get("original_name") or path.name
    if not path.is_file():
        raise UnknownLayout(f"{name}: source file is missing")
    job_id = job.get("id")
    with timing.timed("read_clean", scope="job_runner", job_id=job_id, file=name):
        frame = read_clean(path)
    headers = list(frame.columns)
    mapping = _mapping_for(job, carrier_id, headers, conn=conn)
    if mapping is None:
        missing = missing_required_columns(headers)
        if missing:
            raise UnknownLayout(
                f"{name}: cannot find the {', '.join(missing)} column(s) in this layout - "
                "map them on the Mapping tab")
        cycle, cycle_source = _billing_cycle(frame, job)
        init, increment = parse_billing_cycle(cycle)
        cfg = {"default_init_duration": init, "default_increment": increment}
    else:
        column_map, transforms = mapping
        cycle, cycle_source = _mapped_cycle(frame, column_map, job)
        init, increment = parse_billing_cycle(cycle)
        cfg = {"column_map": column_map, "transforms": transforms,
               "default_init_duration": init, "default_increment": increment}
    with timing.timed("map_to_template", scope="job_runner", job_id=job_id, file=name):
        converted = to_template(frame, cfg)
    return {"original": original, "frame": converted, "cycle": cycle,
            "cycle_source": cycle_source}


def _mapping_for(job: dict, carrier_id, headers, *, conn=None):
    raw_map = job.get("column_map_json")
    if raw_map:
        try:
            column_map = json.loads(raw_map)
        except ValueError:
            column_map = None
        if isinstance(column_map, dict) and column_map:
            transforms = {}
            if job.get("transforms_json"):
                try:
                    transforms = json.loads(job["transforms_json"]) or {}
                except ValueError:
                    transforms = {}
            return column_map, transforms
    profile = learning.get_active_profile(carrier_id, headers, conn=conn)
    if profile:
        return profile["column_map"], profile.get("transforms") or {}
    # Learned mappings are shared across all trunks/carriers; only the column mapping travels,
    # never another carrier's transforms (rate scale / currency stripping stay carrier-scoped).
    global_profile = learning.get_global_profile(headers, conn=conn)
    if global_profile:
        return global_profile["column_map"], {}
    global_map = learning.resolve_global_mapping(headers, conn=conn)
    if global_map:
        return global_map, {}
    return None


def _mapped_cycle(frame, column_map: dict, job: dict) -> tuple[str, str]:
    lookup = {learning.normalize_header(header): index
              for index, header in enumerate(frame.columns)}

    def values(source_name):
        if not source_name:
            return []
        index = lookup.get(learning.normalize_header(source_name))
        if index is None:
            return []
        series = frame.iloc[:, index].astype("string").fillna("").str.strip()
        return [str(value) for value in series if str(value)]

    inits = values(column_map.get("init_duration"))
    increments = values(column_map.get("increment"))
    if (inits and increments and len(set(inits)) == 1 and len(set(increments)) == 1):
        cycle = f"{inits[0]}/{increments[0]}"
        try:
            parse_billing_cycle(cycle)
            return cycle, "csv"
        except ValueError:
            pass
    if job.get("billing_cycle"):
        return str(job["billing_cycle"]), "operator"
    return config.DEFAULT_BILLING_CYCLE, "default"


def _billing_cycle(frame, job: dict) -> tuple[str, str]:
    if needs_billing_cycle(frame):
        if job.get("billing_cycle"):
            return str(job["billing_cycle"]), "operator"
        return config.DEFAULT_BILLING_CYCLE, "default"
    columns = resolve_columns(list(frame.columns))

    def values(canonical: str):
        index = columns.get(canonical)
        if index is None:
            return set()
        series = frame.iloc[:, index].astype("string").fillna("").str.strip()
        return {str(v) for v in series if str(v)}

    inits, increments = values("init_duration"), values("increment")
    if len(inits) == 1 and len(increments) == 1:
        cycle = f"{next(iter(inits))}/{next(iter(increments))}"
        try:
            parse_billing_cycle(cycle)
            return cycle, "csv"
        except ValueError:
            pass
    if job.get("billing_cycle"):
        return str(job["billing_cycle"]), "operator"
    return config.DEFAULT_BILLING_CYCLE, "default"


def _csv_dates(frames) -> tuple[list[str], bool]:
    """Distinct valid ISO dates in the converted frames, and whether any value was unusable."""
    valid: set[str] = set()
    invalid = False
    for frame in frames:
        if "effective_date" not in frame.columns:
            continue
        for value in frame["effective_date"].tolist():
            text = str(value).strip()
            if not text:
                continue
            day = dates.to_date(text)
            if day is None:
                invalid = True
            else:
                valid.add(day.strftime(config.EFFECTIVE_DATE_FORMAT))
    return sorted(valid), invalid


def _resolve_date(job: dict, frames) -> tuple[str | None, str]:
    explicit = job.get("effective_date")
    source = str(job.get("effective_date_source") or "").strip()
    if explicit:
        try:
            chosen = dates.to_iso(str(explicit))
        except ValueError:
            chosen = None
        if chosen is not None:
            if source == "filename_hint":
                valid, invalid = _csv_dates(frames)
                if valid or invalid:
                    differing = [day for day in valid if day != chosen]
                    if differing or invalid:
                        found = ", ".join(valid) if valid else "an unreadable date"
                        raise NeedsInput(
                            f"effective date {chosen} came from the filename but the file "
                            f"contains {found} - confirm or change the effective date on the "
                            "Inputs page")
            return chosen, ("filename_hint" if source == "filename_hint" else "operator")
    valid, invalid = _csv_dates(frames)
    if invalid:
        return None, "missing"
    if len(valid) > 1:
        raise NeedsInput(
            "the file contains several effective dates "
            f"({', '.join(valid)}) - set one on the job")
    if len(valid) == 1:
        return valid[0], "csv"
    return None, "missing"


def _overall_cycle(prepared: list[dict], job: dict) -> tuple[str, str]:
    cycles = {item["cycle"]: item["cycle_source"] for item in prepared}
    if len(cycles) == 1:
        cycle, source = next(iter(cycles.items()))
    else:
        cycle = prepared[0]["cycle"]
        source = prepared[0]["cycle_source"]
    if job.get("billing_cycle") and all(item["cycle_source"] == "operator"
                                        for item in prepared):
        return str(job["billing_cycle"]), "operator"
    return cycle, source


def _extracted(originals, carrier_name, trunk_name, chosen_date, date_source,
               cycle, cycle_source) -> list[dict]:
    file_names = ", ".join(str(f.get("original_name") or Path(f["path"]).name)
                           for f in originals)
    return [
        {"field": "carrier", "value": carrier_name or "",
         "source": "trunk_default" if carrier_name else "missing",
         "confidence": 0.9 if carrier_name else 0.0},
        {"field": "trunk", "value": trunk_name or "",
         "source": "operator" if trunk_name else "missing",
         "confidence": 1.0 if trunk_name else 0.0},
        {"field": "effective_date", "value": chosen_date or "", "source": date_source,
         "confidence": (1.0 if chosen_date else 0.0)
         if date_source != "filename_hint" else 0.8},
        {"field": "billing_cycle", "value": cycle, "source": cycle_source,
         "confidence": 1.0},
        {"field": "files", "value": file_names, "source": "upload", "confidence": 1.0},
    ]


def _converted_path(job_id: int, index: int, original: dict,
                    moment: dt.datetime) -> Path:
    name = original.get("original_name") or Path(original["path"]).name
    stem = uploads.safe_name(Path(name).stem)
    folder = Path(config.ARCHIVE_DIR) / f"{moment:%Y}" / f"{moment:%m}"
    return folder / f"{job_id}_{index}_{stem}.converted.csv"


def _moment(now: str | None) -> dt.datetime:
    if now:
        try:
            return dt.datetime.strptime(now, config.UTC_FORMAT).replace(
                tzinfo=dt.timezone.utc)
        except ValueError:
            pass
    return dt.datetime.now(dt.timezone.utc)


def _cleanup_partial(job_id: int, conn) -> None:
    try:
        jobs.clear_diff(job_id, conn=conn)
        jobs.remove_files_by_role(job_id, "converted", delete_on_disk=True, conn=conn)
        jobs.replace_findings(job_id, [], conn=conn)
    except Exception:  # noqa: BLE001 - cleanup must not mask the original error
        pass
