"""Dashboard upload staging, validation, SHA-256 archiving and duplicate detection (DASHBOARD_PLAN D1)."""
from __future__ import annotations

import datetime as dt
import hashlib
import os
import re
import shutil
import tempfile
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import config
import db

DECK_EXTENSIONS = (".csv", ".xlsx")
ALLOWED_EXTENSIONS = (*DECK_EXTENSIONS, ".zip")
CHUNK = 1024 * 1024
PENDING_DIR_NAME = "upload_pending"
PENDING_MAX_AGE_SECONDS = 3600


def pending_root() -> Path:
    """Staging root for uploads awaiting duplicate confirmation (beside the archive)."""
    return Path(config.ARCHIVE_DIR).resolve().parent / PENDING_DIR_NAME


def cleanup_pending_uploads(*, root: str | Path | None = None,
                            max_age_seconds: int = PENDING_MAX_AGE_SECONDS,
                            now_ts: float | None = None) -> int:
    """Remove abandoned duplicate-confirmation staging folders older than the cutoff."""
    base = Path(root) if root is not None else pending_root()
    if not base.is_dir():
        return 0
    cutoff = (now_ts if now_ts is not None else time.time()) - max(60, int(max_age_seconds))
    removed = 0
    try:
        entries = list(base.iterdir())
    except OSError:
        return 0
    for entry in entries:
        try:
            if entry.is_dir() and entry.stat().st_mtime < cutoff:
                shutil.rmtree(entry, ignore_errors=True)
                removed += 1
        except OSError:
            continue
    return removed


def _usable_zip_member(name: str) -> bool:
    """CSV/XLSX entries only, skipped macOS debris/hidden files, only relative safe paths."""
    path = PurePosixPath(str(name).replace("\\", "/"))
    if not path.parts or path.is_absolute():
        return False
    if any(part.startswith(".") or part == "__MACOSX" for part in path.parts):
        return False
    if ".." in path.parts:
        return False
    return path.suffix.lower() in DECK_EXTENSIONS


def extract_archive(staged: StagedFile, *, staging_dir: Path,
                    max_bytes: int) -> list[StagedFile]:
    """Extract every CSV/XLSX member (including nested folders) from a staged zip."""
    extracted: list[StagedFile] = []
    created: list[Path] = []
    total_all = 0
    try:
        with zipfile.ZipFile(staged.temp_path) as archive:
            members = [
                info for info in archive.infolist()
                if not info.is_dir() and _usable_zip_member(info.filename)
            ]
            if not members:
                raise UploadError(
                    f"{staged.original_name}: no CSV or XLSX files found in the zip")
            declared = sum(info.file_size for info in members)
            if declared > max_bytes:
                raise UploadError(
                    f"{staged.original_name}: archive expands beyond the "
                    f"{max_bytes // (1024 * 1024)} MB upload limit")
            for info in members:
                member_path = PurePosixPath(str(info.filename).replace("\\", "/"))
                display = f"{staged.original_name}/{member_path.as_posix()}"
                clean = safe_name(member_path.name)
                fd, tmp_name = tempfile.mkstemp(
                    dir=staging_dir, prefix="unzipped-",
                    suffix=Path(clean).suffix.lower())
                os.close(fd)
                temp_path = Path(tmp_name)
                created.append(temp_path)
                hasher = hashlib.sha256()
                total = 0
                with archive.open(info) as source, open(temp_path, "wb") as out:
                    while True:
                        chunk = source.read(CHUNK)
                        if not chunk:
                            break
                        total += len(chunk)
                        total_all += len(chunk)
                        if total_all > max_bytes:
                            raise UploadError(
                                f"{staged.original_name}: archive expands beyond the "
                                f"{max_bytes // (1024 * 1024)} MB upload limit")
                        hasher.update(chunk)
                        out.write(chunk)
                if total == 0:
                    raise UploadError(f"{display}: file is empty")
                extracted.append(StagedFile(
                    temp_path=temp_path, original_name=display, safe_name=clean,
                    sha256=hasher.hexdigest(), size_bytes=total))
    except UploadError:
        for path in created:
            path.unlink(missing_ok=True)
        raise
    except (zipfile.BadZipFile, zipfile.LargeZipFile, RuntimeError, OSError) as exc:
        for path in created:
            path.unlink(missing_ok=True)
        raise UploadError(f"{staged.original_name}: cannot extract zip: {exc}") from exc
    staged.temp_path.unlink(missing_ok=True)
    return extracted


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


def remove_unreferenced(paths, *, conn=None) -> list[Path]:
    """Delete archived files no ``job_files`` row points at (failed upload-job cleanup).

    ``commit`` can reuse a file already referenced by another job, so anything still referenced
    is left alone; only newly orphaned archive copies are removed.
    """
    targets = sorted({Path(p) for p in (paths or []) if p is not None})
    if not targets:
        return []
    owned = conn is None
    active = conn or db.connect()
    removed: list[Path] = []
    try:
        for path in targets:
            row = active.execute(
                "SELECT 1 FROM job_files WHERE path=? LIMIT 1", (str(path),)).fetchone()
            if row is not None:
                continue
            try:
                path.unlink()
            except FileNotFoundError:
                continue
            removed.append(path)
        return removed
    finally:
        if owned:
            active.close()


def cleanup_archived_files(paths, *, archive_root=None) -> list[Path]:
    """Remove archive copies that no ``job_files`` row references (never touches outside paths)."""
    root = Path(archive_root if archive_root is not None else config.ARCHIVE_DIR).resolve()
    safe: list[Path] = []
    for raw in paths or []:
        if raw is None:
            continue
        path = Path(str(raw))
        try:
            path.resolve().relative_to(root)
        except (OSError, ValueError):
            continue
        if path not in safe:
            safe.append(path)
    return remove_unreferenced(safe)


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
