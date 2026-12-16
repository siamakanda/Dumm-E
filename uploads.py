"""Dashboard upload staging, validation, SHA-256 archiving and duplicate detection (DASHBOARD_PLAN D1)."""
from __future__ import annotations

import datetime as dt
import hashlib
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

import config
import db

ALLOWED_EXTENSIONS = (".csv", ".xlsx", ".zip")
CHUNK = 1024 * 1024


class UploadError(ValueError):
    """A file rejected before it could become a job."""


@dataclass
class StagedFile:
    temp_path: Path
    original_name: str
    safe_name: str
    sha256: str
    size_bytes: int


def validate_filename(name: str) -> str:
    """Return the base name, or raise when the extension is not allowed."""
    clean = Path(str(name or "")).name
    if not clean or clean in (".", ".."):
        raise UploadError("a file has no name")
    if Path(clean).suffix.lower() not in ALLOWED_EXTENSIONS:
        raise UploadError(f"{clean}: unsupported file type (use CSV, XLSX or ZIP)")
    return clean


def safe_name(name: str) -> str:
    """A filename safe for a stored archive path."""
    base = Path(str(name)).name
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", base)
    return cleaned.strip("._") or "file"


def archive_path(sha256: str, original_name: str, *,
                 when: dt.datetime | None = None) -> Path:
    """``ARCHIVE_DIR/<yyyy>/<mm>/<sha256-prefix>_<safe_name>``."""
    moment = when or dt.datetime.now(dt.timezone.utc)
    folder = Path(config.ARCHIVE_DIR) / f"{moment:%Y}" / f"{moment:%m}"
    return folder / f"{sha256[:16]}_{safe_name(original_name)}"


def copy_limited(source, dest: Path, *, max_bytes: int) -> tuple[str, int]:
    """Stream ``source`` into ``dest`` while hashing, refusing anything over ``max_bytes``."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    hasher = hashlib.sha256()
    total = 0
    limit_mb = max(1, max_bytes // (1024 * 1024))
    try:
        with open(dest, "wb") as out:
            while True:
                chunk = source.read(CHUNK)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise UploadError(f"{dest.name}: file is larger than the {limit_mb} MB limit")
                hasher.update(chunk)
                out.write(chunk)
        if total == 0:
            raise UploadError(f"{dest.name}: file is empty")
    except Exception:
        try:
            dest.unlink()
        except FileNotFoundError:
            pass
        raise
    return hasher.hexdigest(), total


def stage_upload(source, original_name: str, *, staging_dir: Path,
                 max_bytes: int) -> StagedFile:
    """Validate and copy one upload into a staging directory, hashing as it goes."""
    clean = validate_filename(original_name)
    staging_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=staging_dir, prefix="upload-",
                                    suffix=Path(clean).suffix.lower())
    os.close(fd)
    temp_path = Path(tmp_name)
    try:
        sha256, size = copy_limited(source, temp_path, max_bytes=max_bytes)
    except Exception:
        try:
            temp_path.unlink()
        except FileNotFoundError:
            pass
        raise
    return StagedFile(temp_path=temp_path, original_name=clean, safe_name=safe_name(clean),
                      sha256=sha256, size_bytes=size)


def commit(staged: StagedFile, *, when: dt.datetime | None = None) -> Path:
    """Move a staged upload into the archive (or reuse an identical archived file)."""
    final = archive_path(staged.sha256, staged.original_name, when=when)
    final.parent.mkdir(parents=True, exist_ok=True)
    if final.exists():
        staged.temp_path.unlink(missing_ok=True)
    else:
        shutil.move(str(staged.temp_path), final)
    return final


def find_duplicates(hashes, *, conn=None) -> dict[str, int]:
    """``{sha256: job_id}`` for files already attached to a non-failed job."""
    values = sorted({h for h in hashes if h})
    if not values:
        return {}
    placeholders = ",".join("?" * len(values))
    owned = conn is None
    active = conn or db.connect()
    try:
        rows = active.execute(
            "SELECT jf.sha256, MIN(j.id) AS job_id FROM job_files jf"
            " JOIN jobs j ON j.id = jf.job_id"
            f" WHERE jf.sha256 IN ({placeholders}) AND j.status != 'failed'"
            " GROUP BY jf.sha256", values).fetchall()
        return {str(row[0]): int(row[1]) for row in rows}
    finally:
        if owned:
            active.close()
