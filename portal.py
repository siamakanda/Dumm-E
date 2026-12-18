"""requests-based client for the SBC switch portal's JSON admin API.

All portal-specific URLs live here and nowhere else.
"""
from __future__ import annotations

import csv
import io
import re
import time
from pathlib import Path

import requests

import config
import timing
from ui import console


_EXPORT_FIELDS = ("prefix", "inter_rate", "intra_rate", "indeterminate_rate",
                  "connect_fee", "init_duration", "increment", "grace_time")
_EXPORT_HEADERS = {
    "prefix": "prefix",
    "destination": "destination",
    "inter rate": "inter_rate",
    "inter_rate": "inter_rate",
    "intra rate": "intra_rate",
    "intra_rate": "intra_rate",
    "indeterminate rate": "indeterminate_rate",
    "indeterminate_rate": "indeterminate_rate",
    "connect fee": "connect_fee",
    "connect_fee": "connect_fee",
    "init duration": "init_duration",
    "init_duration": "init_duration",
    "increment": "increment",
    "grace time": "grace_time",
    "grace_time": "grace_time",
}


def _norm_export_header(value) -> str:
    return " ".join(str(value or "").replace("\ufeff", "").strip().lower()
                    .replace("_", " ").split())


def _parse_export_csv(text: str, *, on_progress=None) -> list[dict]:
    reader = csv.DictReader(io.StringIO(text))
    source_for: dict[str, str] = {}
    for header in reader.fieldnames or []:
        canonical = _EXPORT_HEADERS.get(_norm_export_header(header))
        if canonical and canonical not in source_for:
            source_for[canonical] = header
    if not all(name in source_for for name in ("prefix", "inter_rate", "intra_rate")):
        raise RuntimeError("export CSV is missing prefix/inter/intra columns")
    rows: list[dict] = []
    for index, row in enumerate(reader, start=1):
        prefix = str(row.get(source_for["prefix"]) or "").strip()
        if not prefix:
            continue
        item = {}
        for name in _EXPORT_FIELDS:
            source = source_for.get(name)
            value = row.get(source) if source is not None else None
            item[name] = "" if value is None else str(value).strip()
        rows.append(item)
        if on_progress is not None and index % 10000 == 0:
            try:
                on_progress(len(rows))
            except Exception:  # noqa: BLE001 - progress must not break parsing
                pass
    if on_progress is not None:
        try:
            on_progress(len(rows))
        except Exception:  # noqa: BLE001
            pass
    return rows


class Portal:
    """Thin requests wrapper around the switch portal's JSON admin API."""

    RETRY_STATUS = frozenset({500, 502, 503, 504})
    RETRY_ATTEMPTS = 3
    # The switch caps rate pages at 500. A 29k-row active deck now needs ~59 GETs instead of
    # 148, keeping the diff inside the endpoint's 120 requests/min rate limit.
    PAGE_SIZE = 500

    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update({
            "accept": "application/json",
            "user-agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/157.0.0.0 Safari/537.36"
            ),
            "origin": config.BASE_URL,
        })

    def __enter__(self) -> "Portal":
        config.require_credentials()
        with console.spinner("logging in"):
            self.login()
        return self

    def __exit__(self, *exc) -> None:
        self.session.close()

    # ---- low-level -------------------------------------------------------
    def _url(self, path: str) -> str:
        return f"{config.BASE_URL}/api/admin/v1/{path.lstrip('/')}"

    @classmethod
    def _retries_by_default(cls, method: str, retry: bool | None) -> bool:
        """Whether a method is safe to repeat automatically.

        GET/HEAD and idempotent writes can be retried; POST is not repeated by default. A
        create or import POST may already have been committed before a 5xx reaches us, so a
        blind retry can create a second deck or import the same rates twice.
        """
        if retry is not None:
            return retry
        return method.upper() in {"GET", "HEAD", "PUT", "DELETE", "PATCH"}

    def _request(self, method: str, path: str, *, retry: bool | None = None,
                 _reauth: bool = True, **kwargs) -> requests.Response:
        """HTTP call with a bounded retry for safe methods (5xx, connection, timeout)."""
        timeout = kwargs.pop("timeout", 60)
        url = self._url(path)
        attempts = self.RETRY_ATTEMPTS if self._retries_by_default(method, retry) else 1
        last_error: Exception | None = None
        endpoint = re.sub(r"(?<=/)\d+(?=/|$)", "{id}", path.lstrip("/"))
        label = f"{method.upper()} {endpoint}"
        for attempt in range(attempts):
            started = time.perf_counter()
            try:
                response = self.session.request(method, url, timeout=timeout, **kwargs)
            except requests.RequestException as exc:
                timing.record(label, (time.perf_counter() - started) * 1000.0,
                              scope="portal", error=type(exc).__name__, attempt=attempt + 1)
                last_error = exc
            else:
                timing.record(label, (time.perf_counter() - started) * 1000.0,
                              scope="portal", status=response.status_code,
                              attempt=attempt + 1)
                if response.status_code == 401 and _reauth and path.lstrip("/") != "session/login":
                    # The session cookie expired. Re-authenticate once and replay this request;
                    # a 401 means it was not applied, so even a POST is safe to repeat here.
                    self.login()
                    return self._request(method, path, retry=retry, _reauth=False,
                                         timeout=timeout, **kwargs)
                if (response.status_code == 429 and attempt < attempts - 1
                        and path.lstrip("/") != "session/login"):
                    time.sleep(self._retry_delay(
                        response, attempt,
                        backoff=float(config.PORTAL_THROTTLE_BACKOFF_SECONDS),
                        max_wait=float(config.PORTAL_THROTTLE_MAX_WAIT_SECONDS)))
                    last_error = None
                    continue
                if response.status_code not in self.RETRY_STATUS:
                    return response
                last_error = None
                if attempt == attempts - 1:
                    return response
            if attempt < attempts - 1:
                time.sleep(0.5 * (2 ** attempt))
        raise last_error if last_error else RuntimeError(f"{method} {path} failed")

    def login(self) -> dict:
        attempts = max(1, int(config.PORTAL_LOGIN_ATTEMPTS))
        response = None
        for attempt in range(attempts):
            response = self._request(
                "POST", "session/login", retry=True, _reauth=False,
                json={"username": config.USERNAME, "password": config.PASSWORD},
            )
            if response.status_code == 200:
                return response.json()
            if response.status_code == 429 and attempt < attempts - 1:
                time.sleep(self._login_retry_delay(response, attempt))
                continue
            break
        status = getattr(response, "status_code", None)
        text = getattr(response, "text", "")
        hint = (" - portal sign-in is throttled; wait a moment before retrying"
                if status == 429 else "")
        raise RuntimeError(f"Login failed ({status}): {text[:300]}{hint}")

    @staticmethod
    def _login_retry_delay(response, attempt: int) -> float:
        """Honour a numeric Retry-After when small, otherwise bounded exponential backoff."""
        return Portal._retry_delay(
            response, attempt,
            backoff=float(config.PORTAL_LOGIN_BACKOFF_SECONDS),
            max_wait=float(config.PORTAL_LOGIN_MAX_WAIT_SECONDS))

    @staticmethod
    def _retry_delay(response, attempt: int, *, backoff: float, max_wait: float) -> float:
        limit = max(0.0, float(max_wait))
        headers = getattr(response, "headers", {}) or {}
        retry_after = None
        try:
            raw = headers.get("Retry-After") or headers.get("retry-after")
            if raw is not None:
                retry_after = float(str(raw).strip())
        except (TypeError, ValueError):
            retry_after = None
        if retry_after is not None and retry_after >= 0:
            delay = retry_after
        else:
            delay = float(backoff) * (2 ** attempt)
        return min(max(0.0, delay), limit)

    # ---- read ------------------------------------------------------------
    def _json_body(self, response, action: str) -> dict:
        status = getattr(response, "status_code", 200)
        if status not in (200, 201, 202):
            text = getattr(response, "text", "")
            raise RuntimeError(f"{action} failed ({status}): {text[:300]}")
        try:
            return response.json()
        except ValueError as exc:
            text = getattr(response, "text", "")
            raise RuntimeError(f"{action} returned invalid JSON: {text[:300]}") from exc

    def _paginate(self, path: str, key: str, params: dict | None = None, *,
                  max_items: int = 50_000, min_interval: float = 0.0,
                  on_progress=None) -> list[dict]:
        """Walk limit/offset pages - the API returns 50 per page unless asked otherwise."""
        items: list[dict] = []
        offset = 0
        last_start = None
        while True:
            if min_interval > 0 and last_start is not None:
                wait = min_interval - (time.monotonic() - last_start)
                if wait > 0:
                    time.sleep(wait)
            last_start = time.monotonic()
            query = {**(params or {}), "limit": self.PAGE_SIZE, "offset": offset}
            body = self._json_body(self._request("GET", path, params=query), f"GET {path}")
            batch = body.get(key) or []
            items.extend(batch)
            if not batch:
                return items
            if on_progress is not None:
                try:
                    on_progress(len(items))
                except Exception:  # noqa: BLE001 - progress must never break pagination
                    pass
            # The response reports the limit it actually applied. If the server capped below
            # our requested page size, a short page is not the end - keep walking.
            reported_limit = int(body.get("limit") or self.PAGE_SIZE)
            if len(batch) < reported_limit:
                return items
            offset += len(batch)
            if len(items) > max_items:           # runaway guard: never truncate silently
                raise RuntimeError(
                    f"GET {path} returned more than {max_items:,} items - refusing to "
                    "truncate; narrow the query or raise the guard")

    def list_carriers(self) -> list[dict]:
        return self._paginate("carriers", "carriers")

    def list_trunks(self, carrier_id: int | None = None) -> list[dict]:
        params = {} if carrier_id is None else {"carrier_id": carrier_id}
        return self._paginate("carrier-trunks", "carrier-trunks", params)

    def list_decks(self) -> list[dict]:
        """All rate decks, normalized to ``{deck_id, name, type, mode, status}``."""
        out = []
        for deck in self._paginate("rate-decks", "rate-decks"):
            out.append({
                "deck_id": deck.get("id"),
                "name": deck.get("name", ""),
                "type": deck.get("type", ""),
                "mode": deck.get("mode", ""),
                "status": "enabled" if deck.get("enabled") else "disabled",
            })
        return out

    def find_deck_id(self, name: str) -> int | None:
        target = str(name).strip()
        ids = [d["deck_id"] for d in self.list_decks() if str(d["name"]).strip() == target]
        return max(ids) if ids else None

    def get_deck(self, deck_id: int) -> dict:
        """One rate deck's detail (``enabled``, ``rate_count``, ``assigned_count`` …)."""
        response = self._request("GET", f"rate-decks/{deck_id}")
        if response.status_code != 200:
            raise RuntimeError(f"get deck {deck_id} failed ({response.status_code}): "
                               f"{response.text[:300]}")
        return response.json()

    def get_trunk(self, trunk_id: int) -> dict:
        """The editable trunk object; the API wraps it as ``{owner, trunk}``."""
        response = self._request("GET", f"carrier-trunks/{trunk_id}")
        if response.status_code != 200:
            raise RuntimeError(f"get trunk {trunk_id} failed ({response.status_code}): "
                               f"{response.text[:300]}")
        body = response.json()
        return body.get("trunk", body)

    def get_trunk_active_deck_id(self, trunk_id: int) -> int | None:
        """The deck currently assigned to a trunk, or ``None`` when it has none."""
        return self.get_trunk(trunk_id).get("rate_deck_id")

    def get_deck_row_count(self, deck_id: int) -> int:
        """How many rate rows the switch currently holds for a deck."""
        return int(self.get_deck(deck_id).get("rate_count") or 0)

    def get_deck_rows(self, deck_id: int, *, on_progress=None) -> list[dict]:
        """Every rate row in a deck, for the diff against the trunk's live deck.

        Prefers the switch's async CSV export (one POST + poll + one file GET); falls back to
        paced ``limit/offset`` pagination if export is unavailable. Money is kept as **text**
        (compared as ``Decimal`` by the diff); only the fields the diff needs are kept.
        """
        if config.RATES_EXPORT_ENABLED:
            export_error = None
            try:
                rows = self._export_deck_rows(deck_id, on_progress=on_progress)
                if rows:
                    return rows
                export_error = "export returned no rows"
            except Exception as exc:  # noqa: BLE001 - fall back to paced pagination
                export_error = f"{type(exc).__name__}: {exc}"
            # Make the fallback observable: a silently broken export would quietly push every
            # diff back to the multi-minute paginated path.
            timing.record("export_deck_rows_fallback", 0.0, scope="portal",
                          deck_id=deck_id, error=str(export_error)[:240])
        rows = self._paginate(
            f"rate-decks/{deck_id}/rates", "rates", max_items=config.DIFF_MAX_ROWS,
            min_interval=float(config.RATES_MIN_INTERVAL_SECONDS), on_progress=on_progress)
        fields = ("prefix", "inter_rate", "intra_rate", "indeterminate_rate",
                  "connect_fee", "init_duration", "increment", "grace_time")
        return [{name: row.get(name) for name in fields} for row in rows]

    def _export_deck_rows(self, deck_id: int, *, on_progress=None) -> list[dict]:
        started = time.perf_counter()
        response = self._request(
            "POST", f"rate-decks/{deck_id}/rates/export", params={"search": ""},
            json={}, retry=False, timeout=60)
        body = self._json_body(response, f"POST rate-decks/{deck_id}/rates/export")
        job_id = body.get("id")
        if not job_id:
            raise RuntimeError("export job response has no id")
        deadline = time.monotonic() + max(1, int(config.RATES_EXPORT_TIMEOUT_SECONDS))
        job: dict = {}
        while True:
            poll = self._request("GET", f"jobs/{job_id}", timeout=60)
            job = self._json_body(poll, f"GET jobs/{job_id}")
            state = str(job.get("state") or job.get("status") or "").lower()
            if state in ("done", "completed", "complete", "succeeded"):
                break
            if state in ("failed", "error", "cancelled", "canceled"):
                raise RuntimeError(f"export job {job_id} failed: "
                                   f"{job.get('message') or state}")
            if time.monotonic() >= deadline:
                raise RuntimeError(f"export job {job_id} timed out")
            time.sleep(float(config.RATES_EXPORT_POLL_SECONDS))
        file_response = self._request("GET", f"jobs/{job_id}/file", timeout=300)
        if file_response.status_code != 200:
            raise RuntimeError(f"export file download failed ({file_response.status_code})")
        content = getattr(file_response, "content", b"") or b""
        try:
            text = content.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = content.decode("latin-1", errors="replace")
        rows = _parse_export_csv(text, on_progress=on_progress)
        timing.record("export_deck_rows", (time.perf_counter() - started) * 1000.0,
                      scope="portal", deck_id=deck_id, rows=len(rows),
                      export_job_id=job_id)
        return rows

    # ---- write -----------------------------------------------------------
    def assign_rate_deck(self, trunk_id: int, deck_id: int, *, inbound: bool = False) -> dict:
        """Point a trunk's cost deck at ``deck_id`` (partial PATCH of just that field)."""
        field = "inbound_rate_deck_id" if inbound else "rate_deck_id"
        response = self._request("PATCH", f"carrier-trunks/{trunk_id}", json={field: deck_id})
        if response.status_code not in (200, 201, 204):
            raise RuntimeError(f"assign deck {deck_id} to trunk {trunk_id} failed "
                               f"({response.status_code}): {response.text[:300]}")
        try:
            return response.json()
        except ValueError:
            return {}

    def create_rate_deck(self, name: str, *, description: str = "", lrn_billing: bool = True,
                         deck_type: str = "carrier", currency: str = "USD",
                         mode: str = "npanxx", enabled: bool = True) -> dict:
        """Create a deck and return the raw API response (``id``, ``name``, ``reload_pushed``).

        A create POST is never retried blindly. If the request failed transiently, the deck may
        already exist; look it up by name and reuse that id rather than creating a duplicate.
        """
        payload = {
            "name": name, "type": deck_type, "currency": currency, "mode": mode,
            "description": description or name, "enabled": enabled, "lrn_billing": lrn_billing,
        }
        try:
            response = self._request("POST", "rate-decks", retry=False, json=payload)
        except requests.RequestException:
            recovered = self._recover_created_deck(name)
            if recovered is not None:
                return recovered
            raise
        if response.status_code not in (200, 201):
            if response.status_code == 409 or response.status_code in self.RETRY_STATUS:
                recovered = self._recover_created_deck(name)
                if recovered is not None:
                    return recovered
            raise RuntimeError(f"create deck failed ({response.status_code}): {response.text[:300]}")
        return response.json()

    def _recover_created_deck(self, name: str) -> dict | None:
        """The deck a failed create may have committed, found by its unique name."""
        try:
            existing = self.find_deck_id(name)
        except (RuntimeError, requests.RequestException):
            return None
        if existing is None:
            return None
        return {"id": existing, "name": name, "reload_pushed": None, "recovered": True}

    def delete_rate_deck(self, deck_id: int) -> bool:
        """Delete a deck (used only to clean up a deck whose upload failed)."""
        response = self._request("DELETE", f"rate-decks/{deck_id}")
        return response.status_code in (200, 204)

    def upload_rate_deck(self, deck_id: int, csv_path) -> dict:
        """Upload a converted CSV via the async import job; poll until done."""
        path = Path(csv_path)
        upload_url = self._url(f"rate-decks/{deck_id}/rates/import")

        def post_once():
            with open(path, "rb") as handle:
                return self.session.post(
                    upload_url,
                    files={"file": (path.name, handle, "text/csv")},
                    timeout=300,
                )

        try:
            response = post_once()
        except requests.RequestException as exc:
            return {"ok": False, "deck_id": deck_id, "error": str(exc)}

        if response.status_code == 401:
            # The session expired before the import was accepted. A 401 was not applied, so
            # re-authenticate and replay the multipart POST exactly once.
            try:
                self.login()
                response = post_once()
            except (requests.RequestException, RuntimeError) as exc:
                return {"ok": False, "deck_id": deck_id, "error": str(exc)}

        url = getattr(response, "url", upload_url)
        if response.status_code != 202:
            return {"ok": False, "url": url, "deck_id": deck_id, "error": response.text[:300]}
        try:
            job = self._json_body(response, "upload rate deck")
            job_id = job["id"]
        except (RuntimeError, KeyError) as exc:
            return {"ok": False, "url": url, "deck_id": deck_id, "error": str(exc)}

        deadline = time.time() + 900
        while time.time() < deadline:
            try:
                current = self._json_body(self._request("GET", f"jobs/{job_id}"), f"poll job {job_id}")
            except (requests.RequestException, RuntimeError) as exc:
                return {"ok": False, "url": url, "deck_id": deck_id, "job_id": job_id, "error": str(exc)}
            state = current.get("state")
            has_errors_file = bool(current.get("has_errors_file"))
            if state == "done":
                result = current.get("result") or {}
                errors = int(result.get("errors") or 0)
                return {"ok": errors == 0, "url": url,
                        "deck_id": deck_id, "job_id": job_id,
                        "imported": result.get("imported", 0), "errors": errors,
                        "has_errors_file": has_errors_file}
            if state in ("failed", "cancelled", "error"):
                return {"ok": False, "url": url, "deck_id": deck_id, "job_id": job_id,
                        "state": state, "error": current.get("message", ""),
                        "has_errors_file": has_errors_file}
            time.sleep(2)
        return {"ok": False, "url": url, "deck_id": deck_id, "job_id": job_id,
                "error": "import job timed out"}
