"""Get the deck file out of an email: save attachments, unzip, follow download links (AGENTS.md M5).

Downloads use ``requests`` (streamed, size-capped). Originals are written under the caller's archive dir;
same-named files are kept apart instead of overwriting each other.
"""
from __future__ import annotations

import logging
import re
import time
import zipfile
from pathlib import Path

import requests

import config
from mailbox import Attachment, ParsedEmail
from retry import retry_call

log = logging.getLogger(__name__)

DECK_SUFFIXES = (".csv", ".xlsx", ".xls")
BLOCKED_CONTENT_TYPES = {"text/html", "text/plain", "application/json", "application/xml"}

def safe_filename(name: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9._\- ]+", "_", Path(name or "").name).strip()
    return clean or "file"

def _unique_path(path: Path) -> Path:
    """Never overwrite an earlier deck with a later attachment of the same name."""
    if not path.exists():
        return path
    for counter in range(2, 1000):
        candidate = path.with_name(f"{path.stem}_{counter}{path.suffix}")
        if not candidate.exists():
            return candidate
    return path.with_name(f"{path.stem}_{int(time.time())}{path.suffix}")

def save_attachment(attachment: Attachment, dest_dir) -> Path:
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = _unique_path(dest_dir / safe_filename(attachment.filename))
    dest.write_bytes(attachment.payload)
    return dest

def extract_zip(path, dest_dir, *, depth: int = 0) -> list[Path]:
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    extracted: list[Path] = []
    try:
        with zipfile.ZipFile(path) as archive:
            members = [m for m in archive.infolist()
                       if not m.is_dir() and "__MACOSX" not in m.filename
                       and not Path(m.filename).name.startswith("._")]      # skip macOS junk
            if len(members) > config.MAX_ZIP_MEMBERS:
                log.warning("%s: %d members exceeds the %d cap - skipping the archive",
                            path.name, len(members), config.MAX_ZIP_MEMBERS)
                return []
            declared = sum(m.file_size for m in members)
            if declared > config.MAX_UNCOMPRESSED_BYTES:
                log.warning("%s: %d bytes uncompressed exceeds the %d cap - skipping the archive",
                            path.name, declared, config.MAX_UNCOMPRESSED_BYTES)
                return []
            for member in members:
                target = _unique_path(dest_dir / safe_filename(member.filename))
                with archive.open(member) as source:
                    target.write_bytes(source.read())
                extracted.append(target)
    except (zipfile.BadZipFile, RuntimeError) as exc:
        # corrupt or password-protected archive: skip it, don't kill the poll
        log.warning("%s: cannot extract (%s)", path.name, exc)
        return []

    if depth < 1:                                    # a zip inside the zip
        for inner in list(extracted):
            if inner.suffix.lower() == ".zip":
                extracted.extend(extract_zip(inner, inner.with_suffix(""), depth=depth + 1))
    return [p for p in extracted if p.suffix.lower() != ".zip"]       # containers are not decks

def _filename_from_response(url: str, response) -> str:
    disposition = response.headers.get("Content-Disposition", "")
    match = re.search(r"""filename\*?=(?:UTF-8'')?"?([^";]+)"?""", disposition)
    if match:
        return safe_filename(match.group(1))
    return safe_filename(Path(url.split("?")[0]).name or "download.bin")

def download_url(url: str, dest_dir, *, use_browser: bool = False, timeout: int = 30) -> Path:
    # `use_browser` is kept for call-site compatibility; downloads are requests-only now.
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    response = retry_call(requests.get, url, timeout=timeout, stream=True, allow_redirects=True,
                          exceptions=(requests.RequestException,), attempts=3, base_delay=0.3)
    try:
        response.raise_for_status()
        content_type = (response.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if content_type in BLOCKED_CONTENT_TYPES:
            raise ValueError(f"{url} returned {content_type}, not a file")
        chunks, total = [], 0
        for chunk in response.iter_content(65536):
            total += len(chunk)
            if total > config.MAX_DOWNLOAD_BYTES:
                raise ValueError(f"{url} is larger than {config.MAX_DOWNLOAD_BYTES} bytes")
            chunks.append(chunk)
    finally:
        response.close()
    payload = b"".join(chunks)
    if payload[:400].lstrip().lower().startswith(b"<!doctype") or payload[:400].lstrip().lower().startswith(b"<html"):
        raise ValueError(f"{url} returned an HTML page, not a file")
    dest = dest_dir / _filename_from_response(url, response)
    dest = _unique_path(dest)
    dest.write_bytes(payload)
    return dest

def fetch_deck_files(parsed: ParsedEmail, dest_dir, *, use_browser: bool = False) -> list[Path]:
    """Save attachments (unzipping any archives) or follow download links; return deck files."""
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    files: list[Path] = []
    for attachment in parsed.attachments:
        path = save_attachment(attachment, dest_dir)
        if path.suffix.lower() == ".zip":
            files.extend(extract_zip(path, dest_dir / path.stem))
        else:
            files.append(path)

    if not any(f.suffix.lower() in DECK_SUFFIXES for f in files):
        for url in parsed.download_links():
            try:
                files.append(download_url(url, dest_dir, use_browser=use_browser))
            except Exception:
                continue

    return [f for f in files if f.suffix.lower() in DECK_SUFFIXES]
