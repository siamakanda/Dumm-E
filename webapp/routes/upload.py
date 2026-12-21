"""Upload screen: multi-file CSV/XLSX upload -> archive + job_files + jobs row."""
from __future__ import annotations

import datetime as dt
import json
import re
import secrets
import shutil
import time
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse

import config
import dates
import db
import directory
import jobs
import uploads
from domain import parse_billing_cycle
from webapp.deps import csrf_protect, render

router = APIRouter()

_PENDING_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
_PENDING_MAX_AGE_SECONDS = 3600
_PENDING_MANIFEST = "manifest.json"


def _pending_root() -> Path:
    """Staging for uploads waiting on duplicate confirmation (beside the archive)."""
    return Path(config.ARCHIVE_DIR).resolve().parent / "upload_pending"


def _cleanup_pending(root: Path, *, current: str | None = None) -> None:
    try:
        entries = list(root.iterdir())
    except OSError:
        return
    cutoff = time.time() - _PENDING_MAX_AGE_SECONDS
    for entry in entries:
        if current and entry.name == current:
            continue
        try:
            if entry.is_dir() and entry.stat().st_mtime < cutoff:
                shutil.rmtree(entry, ignore_errors=True)
        except OSError:
            continue


def _write_manifest(token_dir: Path, staged) -> None:
    payload = [{
        "file": item.temp_path.name,
        "original_name": item.original_name,
        "safe_name": item.safe_name,
        "sha256": item.sha256,
        "size_bytes": int(item.size_bytes),
    } for item in staged]
    (token_dir / _PENDING_MANIFEST).write_text(
        json.dumps({"files": payload}, sort_keys=True), encoding="utf-8")


def _load_pending(root: Path, token: str):
    if not token or not _PENDING_TOKEN_RE.match(token):
        return None
    token_dir = root / token
    manifest = token_dir / _PENDING_MANIFEST
    if not manifest.is_file():
        return None
    try:
        payload = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    staged = []
    for item in payload.get("files") or []:
        name = str(item.get("file") or "")
        if not name or Path(name).name != name:
            continue
        path = token_dir / name
        if not path.is_file():
            return None
        staged.append(uploads.StagedFile(
            temp_path=path,
            original_name=str(item.get("original_name") or name),
            safe_name=str(item.get("safe_name") or name),
            sha256=str(item.get("sha256") or ""),
            size_bytes=int(item.get("size_bytes") or 0)))
    return (token_dir, staged) if staged else None


def _form_context(request: Request, *, errors=None, duplicate_files=None,
                  trunk_id=None, effective_date="", billing_cycle="",
                  confirm_billing_cycle=False, merge_files=False,
                  effective_date_source="", upload_token="",
                  pending_files=None) -> dict:
    return {
        "trunks": directory.list_trunks(),
        "errors": errors or [],
        "duplicate_files": duplicate_files or [],
        "trunk_id": str(trunk_id or ""),
        "effective_date": effective_date,
        "effective_date_source": effective_date_source,
        "billing_cycle": billing_cycle,
        "confirm_billing_cycle": confirm_billing_cycle,
        "merge_files": bool(merge_files),
        "upload_token": upload_token,
        "pending_files": pending_files or [],
        "default_billing_cycle": config.DEFAULT_BILLING_CYCLE,
        "max_upload_mb": config.MAX_UPLOAD_MB,
        "accepted": ",".join(uploads.ALLOWED_EXTENSIONS),
    }


@router.get("/upload", response_class=HTMLResponse)
def upload_form(request: Request) -> HTMLResponse:
    return render(request, "upload/form.html", _form_context(request))


@router.post("/upload", response_class=HTMLResponse,
             dependencies=[Depends(csrf_protect)])
def upload_submit(
    request: Request,
    trunk_id: str = Form(""),
    effective_date: str = Form(""),
    effective_date_source: str = Form(""),
    billing_cycle: str = Form(""),
    confirm_billing_cycle: str = Form(""),
    merge_files: str = Form(""),
    confirm_duplicate: str = Form(""),
    upload_token: str = Form(""),
    files: list[UploadFile] | None = File(default=None),
) -> HTMLResponse:
    user = request.session.get("user") or "operator"
    errors: list[str] = []
    chosen_trunk = (directory.get_trunk(int(trunk_id))
                    if str(trunk_id).isdigit() else None)
    if chosen_trunk is None:
        errors.append("Choose a trunk from the list.")
    root = _pending_root()
    selected = [item for item in (files or []) if item and item.filename]
    token = str(upload_token or "").strip()
    pending = _load_pending(root, token) if token and not selected else None
    if not selected and pending is None:
        if token:
            errors.append("Upload confirmation expired — choose the files again.")
        else:
            errors.append("Choose at least one CSV, XLSX or ZIP file.")
    date_text = str(effective_date or "").strip()
    date_source = ("filename_hint"
                   if str(effective_date_source or "").strip().lower()
                   in ("filename", "filename_hint") else "operator")
    if not date_text and (selected or pending):
        # Fallback when the browser did not prefill: derive a filename hint server-side too.
        names = ([item.filename for item in selected] if selected
                 else [item.original_name for item in pending[1]])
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
    merge_flag = str(merge_files or "").strip().lower() in ("1", "on", "true", "yes")
    confirmed = 1 if cycle_text else 0
    form_values = {
        "trunk_id": trunk_id, "effective_date": date_text,
        "effective_date_source": date_source if date_value else "",
        "billing_cycle": billing_cycle, "confirm_billing_cycle": bool(confirmed),
        "merge_files": merge_flag,
    }
    if errors:
        if pending is not None:
            return render(request, "upload/form.html",
                          _form_context(request, errors=errors, **form_values,
                                        upload_token=token,
                                        pending_files=[s.original_name for s in pending[1]]),
                          status_code=400)
        return render(request, "upload/form.html",
                      _form_context(request, errors=errors, **form_values),
                      status_code=400)

    max_bytes = config.MAX_UPLOAD_MB * 1024 * 1024
    staging_dir = pending[0] if pending is not None else root / secrets.token_urlsafe(24)
    keep_staging = False
    try:
        if pending is not None:
            staged = list(pending[1])
        else:
            root.mkdir(parents=True, exist_ok=True)
            _cleanup_pending(root, current=staging_dir.name)
            staging_dir.mkdir(parents=True, exist_ok=False)
            staged = []
            for item in selected:
                try:
                    source = uploads.stage_upload(
                        item.file, item.filename, staging_dir=staging_dir,
                        max_bytes=max_bytes)
                    if source.original_name.lower().endswith(".zip"):
                        staged.extend(uploads.extract_archive(
                            source, staging_dir=staging_dir, max_bytes=max_bytes))
                    else:
                        staged.append(source)
                except uploads.UploadError as exc:
                    errors.append(str(exc))
            if errors:
                return render(request, "upload/form.html",
                              _form_context(request, errors=errors, **form_values),
                              status_code=400)

        confirmed_dup = str(confirm_duplicate or "").strip().lower() in (
            "1", "on", "true", "yes")
        duplicates = uploads.find_duplicates([s.sha256 for s in staged])
        if duplicates and not confirmed_dup:
            dup_files = [
                {"name": s.original_name, "job_id": duplicates[s.sha256]}
                for s in staged if s.sha256 in duplicates]
            _write_manifest(staging_dir, staged)
            keep_staging = True
            return render(request, "upload/form.html",
                          _form_context(request, duplicate_files=dup_files,
                                        upload_token=staging_dir.name,
                                        pending_files=[s.original_name for s in staged],
                                        **form_values))

        moment = dt.datetime.now(dt.timezone.utc)
        committed = [(s, uploads.commit(s, when=moment)) for s in staged]
        try:
            job_id = _create_upload_job(
                int(trunk_id), committed, actor=user, trunk_name=chosen_trunk["name"],
                effective_date=date_value, effective_date_source=date_source,
                billing_cycle=cycle_text or None,
                billing_cycle_confirmed=bool(confirmed), merge_files=merge_flag)
        except Exception:
            # Do not leave archive orphans behind when the job row could not be written.
            uploads.remove_unreferenced([path for _staged, path in committed])
            raise
        return RedirectResponse(f"/jobs/{job_id}?notice=processing_started",
                                status_code=303)
    finally:
        if not keep_staging and staging_dir.is_dir():
            shutil.rmtree(staging_dir, ignore_errors=True)


def _create_upload_job(trunk_id: int, committed, *, actor: str,
                       trunk_name: str, effective_date=None,
                       effective_date_source=None, billing_cycle=None,
                       billing_cycle_confirmed=False, merge_files=False) -> int:
    date_source = ("filename_hint"
                   if effective_date and effective_date_source == "filename_hint"
                   else ("operator" if effective_date else "missing"))
    extracted = [{"field": "trunk", "value": trunk_name,
                  "source": "operator", "confidence": 1.0}]
    if effective_date:
        extracted.append({"field": "effective_date", "value": effective_date,
                          "source": date_source,
                          "confidence": 0.8 if date_source == "filename_hint" else 1.0})
    if billing_cycle:
        extracted.append({"field": "billing_cycle", "value": billing_cycle,
                          "source": "operator", "confidence": 1.0})
    extracted.append({
        "field": "files",
        "value": ", ".join(staged.original_name for staged, _path in committed),
        "source": "upload", "confidence": 1.0,
    })
    conn = db.connect()
    try:
        job_id = jobs.create_job(
            status="received", trunk_id=trunk_id, source="upload", actor=actor,
            effective_date=effective_date,
            effective_date_source=(date_source if effective_date else None),
            extracted=extracted, conn=conn)
        jobs.update_job_fields(
            job_id, conn=conn, billing_cycle=billing_cycle,
            billing_cycle_confirmed=1 if billing_cycle_confirmed else 0,
            merge_files=1 if merge_files else 0)
        for staged, path in committed:
            jobs.add_file(job_id, role="original", path=str(path),
                          sha256=staged.sha256, size_bytes=staged.size_bytes,
                          original_name=staged.original_name, conn=conn)
        return job_id
    finally:
        conn.close()
