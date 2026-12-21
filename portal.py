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

_STATUS_KINDS = {
    404: "endpoint_moved",
    405: "endpoint_moved",
    410: "endpoint_moved",
    401: "auth",
    403: "auth",
    429: "rate_limited",
}
DEFINITIVE_FAILURE_KINDS = frozenset({
    "endpoint_moved", "auth", "schema", "login_html", "http_error", "unknown",
})
TRANSIENT_FAILURE_KINDS = frozenset({"unreachable", "server_error", "rate_limited"})
FAILURE_KIND_LABELS = {
    "endpoint_moved": "endpoint moved or method changed",
    "auth": "credentials expired or auth scheme changed",
    "schema": "response shape differed from the expected contract",
    "login_html": "portal returned an HTML/login page instead of JSON",
    "unreachable": "switch unreachable (network, timeout or 5xx)",
    "server_error": "switch returned a 5xx server error",
    "rate_limited": "portal rate limited the request (429)",
    "http_error": "unexpected HTTP error",
    "unknown": "unexpected portal failure",
}


class PortalContractError(RuntimeError):
    """A switch call failed or violated the expected response contract.

    ``kind`` classifies the failure (moved endpoint, auth, schema change, HTML login page,
    transient outage...) so health monitoring and alerts can say what actually happened.
    """

    def __init__(self, message: str, *, action: str = "", method: str | None = None,
                 path: str | None = None, status: int | None = None,
                 kind: str = "http_error", detail: str = ""):
        super().__init__(message)
        self.action = action
        self.method = method
        self.path = path
        self.status = status
        self.kind = kind
        self.detail = detail or message


def classify_status(status: int | None) -> str:
    if status is None:
        return "unreachable"
    if status in _STATUS_KINDS:
        return _STATUS_KINDS[status]
    if int(status) >= 500:
        return "server_error"
    return "http_error"


def classify_exception(exc: BaseException) -> str:
    if isinstance(exc, PortalContractError):
        return exc.kind
    if isinstance(exc, requests.Timeout):
        return "unreachable"
    if isinstance(exc, requests.RequestException):
        return "unreachable"
    return "http_error"


def is_definitive_kind(kind: str | None) -> bool:
    return str(kind or "") in DEFINITIVE_FAILURE_KINDS


def kind_label(kind: str | None) -> str:
    return FAILURE_KIND_LABELS.get(str(kind or ""), FAILURE_KIND_LABELS["unknown"])


def _response_text(response) -> str:
    return str(getattr(response, "text", "") or "")


def _looks_like_html(response) -> bool:
    headers = getattr(response, "headers", None) or {}
    try:
        content_type = str(headers.get("content-type") or headers.get("Content-Type") or "")
    except Exception:  # noqa: BLE001 - a strange header object must not crash classification
        content_type = ""
    if "text/html" in content_type.lower():
        return True
    return _response_text(response).lstrip().lower().startswith(("<!doctype", "<html"))


def _contract_error(action: str, detail: str, *, method: str | None = None,
                    path: str | None = None, status: int | None = 200,
                    kind: str = "schema") -> PortalContractError:
    return PortalContractError(f"{action}: {detail}", action=action, method=method,
                               path=path, status=status, kind=kind, detail=detail)


def _require_mapping(value, action: str, *, method: str | None = None,
                     path: str | None = None, status: int | None = 200) -> dict:
    if not isinstance(value, dict):
        raise _contract_error(action, "response is not a JSON object", method=method,
                              path=path, status=status)
    return value


def _require_fields(value, fields, action: str, *, method: str | None = None,
                    path: str | None = None, status: int | None = 200) -> dict:
    mapping = _require_mapping(value, action, method=method, path=path, status=status)
    missing = [name for name in fields if name not in mapping]
    if missing:
        raise _contract_error(action, f"missing required field(s): {', '.join(missing)}",
                              method=method, path=path, status=status)
    return mapping


def _require_int_field(value, name: str, action: str, *, method: str | None = None,
                       path: str | None = None, status: int | None = 200,
                       allow_none: bool = False, minimum: int | None = None) -> int | None:
    _require_fields(value, (name,), action, method=method, path=path, status=status)
    field = value[name]
    if field is None and allow_none:
        return None
    if isinstance(field, bool) or not isinstance(field, int):
        raise _contract_error(action, f"field '{name}' must be an integer", method=method,
                              path=path, status=status)
    if minimum is not None and field < minimum:
        raise _contract_error(action, f"field '{name}' must be >= {minimum}", method=method,
                              path=path, status=status)
    return field


def _require_str_field(value, name: str, action: str, *, method: str | None = None,
                       path: str | None = None, status: int | None = 200) -> str:
    _require_fields(value, (name,), action, method=method, path=path, status=status)
    field = value[name]
    if not isinstance(field, str):
        raise _contract_error(action, f"field '{name}' must be a string", method=method,
                              path=path, status=status)
    return field


def _http_failure(action: str, response, *, method: str | None = None,
                  path: str | None = None) -> PortalContractError:
    status = getattr(response, "status_code", 200)
    text = _response_text(response)
    kind = "login_html" if _looks_like_html(response) else classify_status(status)
    return PortalContractError(f"{action} failed ({status}): {text[:300]}", action=action,
                               method=method, path=path, status=status, kind=kind,
                               detail=text[:300])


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
        if last_error is not None:
            # Carry request context so live-operation health can name the endpoint.
            try:
                setattr(last_error, "method", method.upper())
                setattr(last_error, "path", path.lstrip("/"))
            except Exception:  # noqa: BLE001 - context enrichment is best-effort
                pass
            raise last_error
        raise RuntimeError(f"{method} {path} failed")

    def login(self) -> dict:
        attempts = max(1, int(config.PORTAL_LOGIN_ATTEMPTS))
        response = None
        for attempt in range(attempts):
            response = self._request(
                "POST", "session/login", retry=True, _reauth=False,
                json={"username": config.USERNAME, "password": config.PASSWORD},
            )
            if getattr(response, "status_code", None) == 200:
                return self._json_body(response, "login", method="POST",
                                       path="session/login")
            if getattr(response, "status_code", None) == 429 and attempt < attempts - 1:
                time.sleep(self._login_retry_delay(response, attempt))
                continue
            break
        status = getattr(response, "status_code", None)
        text = _response_text(response)
        hint = (" - portal sign-in is throttled; wait a moment before retrying"
                if status == 429 else "")
        kind = ("login_html" if _looks_like_html(response)
                else classify_status(status))
        raise PortalContractError(
            f"Login failed ({status}): {text[:300]}{hint}", action="login",
            method="POST", path="session/login", status=status, kind=kind,
            detail=text[:300])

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
    def _json_body(self, response, action: str, *, method: str | None = None,
                   path: str | None = None) -> dict:
        status = getattr(response, "status_code", 200)
        if status not in (200, 201, 202):
            raise _http_failure(action, response, method=method, path=path)
        if _looks_like_html(response):
            raise _contract_error(action, "portal returned an HTML/login page instead of JSON",
                                  method=method, path=path, status=status,
                                  kind="login_html")
        try:
            body = response.json()
        except ValueError as exc:
            text = _response_text(response)
            raise PortalContractError(
                f"{action} returned invalid JSON: {text[:300]}", action=action,
                method=method, path=path, status=status, kind="schema",
                detail=text[:300]) from exc
        _require_mapping(body, action, method=method, path=path, status=status)
        return body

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
            response = self._request("GET", path, params=query)
            status = getattr(response, "status_code", 200)
            body = self._json_body(response, f"GET {path}", method="GET", path=path)
            if key not in body:
                raise _contract_error(
                    f"GET {path}", f"response is missing the '{key}' list",
                    method="GET", path=path, status=status)
            batch = body[key]
            if not isinstance(batch, list):
                raise _contract_error(
                    f"GET {path}", f"response '{key}' is not a list",
                    method="GET", path=path, status=status)
            if any(not isinstance(item, dict) for item in batch):
                raise _contract_error(
                    f"GET {path}", f"response '{key}' contains a non-object item",
                    method="GET", path=path, status=status)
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
        items = self._paginate("carriers", "carriers")
        for item in items:
            _require_int_field(item, "id", "GET carriers", method="GET", path="carriers")
            _require_str_field(item, "name", "GET carriers", method="GET", path="carriers")
        return items

    def list_trunks(self, carrier_id: int | None = None) -> list[dict]:
        params = {} if carrier_id is None else {"carrier_id": carrier_id}
        items = self._paginate("carrier-trunks", "carrier-trunks", params)
        for item in items:
            _require_int_field(item, "id", "GET carrier-trunks", method="GET",
                               path="carrier-trunks")
            _require_str_field(item, "name", "GET carrier-trunks", method="GET",
                               path="carrier-trunks")
        return items

    def list_decks(self) -> list[dict]:
        """All rate decks, normalized to ``{deck_id, name, type, mode, status}``."""
        raw = self._paginate("rate-decks", "rate-decks")
        for deck in raw:
            _require_int_field(deck, "id", "GET rate-decks", method="GET", path="rate-decks")
            _require_str_field(deck, "name", "GET rate-decks", method="GET", path="rate-decks")
        return [{
            "deck_id": deck.get("id"),
            "name": deck.get("name", ""),
            "type": deck.get("type", ""),
            "mode": deck.get("mode", ""),
            "status": "enabled" if deck.get("enabled") else "disabled",
        } for deck in raw]

    def find_deck_id(self, name: str) -> int | None:
        target = str(name).strip()
        ids = [d["deck_id"] for d in self.list_decks() if str(d["name"]).strip() == target]
        return max(ids) if ids else None

    def get_deck(self, deck_id: int) -> dict:
        """One rate deck's detail (``enabled``, ``rate_count``, ``assigned_count`` …)."""
        path = f"rate-decks/{deck_id}"
        response = self._request("GET", path)
        status = getattr(response, "status_code", 200)
        if status != 200:
            text = _response_text(response)
            kind = ("login_html" if _looks_like_html(response)
                    else classify_status(status))
            raise PortalContractError(
                f"get deck {deck_id} failed ({status}): {text[:300]}",
                action=f"get deck {deck_id}", method="GET", path=path, status=status,
                kind=kind, detail=text[:300])
        body = self._json_body(response, f"get deck {deck_id}", method="GET", path=path)
        _require_int_field(body, "id", f"get deck {deck_id}", method="GET", path=path)
        _require_str_field(body, "name", f"get deck {deck_id}", method="GET", path=path)
        _require_int_field(body, "rate_count", f"get deck {deck_id}", method="GET",
                           path=path, minimum=0)
        if "enabled" not in body or not isinstance(body["enabled"], bool):
            raise _contract_error(f"get deck {deck_id}",
                                  "field 'enabled' must be a boolean",
                                  method="GET", path=path)
        return body

    def get_trunk(self, trunk_id: int) -> dict:
        """The editable trunk object; the API wraps it as ``{owner, trunk}``."""
        path = f"carrier-trunks/{trunk_id}"
        response = self._request("GET", path)
        status = getattr(response, "status_code", 200)
        if status != 200:
            text = _response_text(response)
            kind = ("login_html" if _looks_like_html(response)
                    else classify_status(status))
            raise PortalContractError(
                f"get trunk {trunk_id} failed ({status}): {text[:300]}",
                action=f"get trunk {trunk_id}", method="GET", path=path, status=status,
                kind=kind, detail=text[:300])
        body = self._json_body(response, f"get trunk {trunk_id}", method="GET", path=path)
        trunk = body.get("trunk", body)
        if not isinstance(trunk, dict):
            raise _contract_error(f"get trunk {trunk_id}", "wrapped 'trunk' is not an object",
                                  method="GET", path=path)
        action = f"get trunk {trunk_id}"
        _require_int_field(trunk, "id", action, method="GET", path=path)
        _require_str_field(trunk, "name", action, method="GET", path=path)
        _require_int_field(trunk, "rate_deck_id", action, method="GET", path=path,
                           allow_none=True, minimum=1)
        return trunk

    def get_trunk_active_deck_id(self, trunk_id: int) -> int | None:
        """The deck currently assigned to a trunk, or ``None`` when it has none."""
        return self.get_trunk(trunk_id).get("rate_deck_id")

    def get_deck_row_count(self, deck_id: int) -> int:
        """How many rate rows the switch currently holds for a deck."""
        return int(self.get_deck(deck_id).get("rate_count") or 0)

    def probe_rates(self, deck_id: int, *, limit: int = 1) -> str:
        """Cheap read-only contract sample of the deck's rates endpoint (one page)."""
        path = f"rate-decks/{deck_id}/rates"
        response = self._request("GET", path, params={"limit": int(limit), "offset": 0})
        status = getattr(response, "status_code", 200)
        body = self._json_body(response, f"GET {path}", method="GET", path=path)
        if "rates" not in body:
            raise _contract_error(f"GET {path}", "response is missing the 'rates' list",
                                  method="GET", path=path, status=status)
        rates = body["rates"]
        if not isinstance(rates, list):
            raise _contract_error(f"GET {path}", "response 'rates' is not a list",
                                  method="GET", path=path, status=status)
        for row in rates:
            _require_fields(row, ("prefix", "inter_rate", "intra_rate"),
                            f"GET {path}", method="GET", path=path, status=status)
        return f"{len(rates)} rate(s)"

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
        path = f"rate-decks/{deck_id}/rates"
        rows = self._paginate(
            path, "rates", max_items=config.DIFF_MAX_ROWS,
            min_interval=float(config.RATES_MIN_INTERVAL_SECONDS), on_progress=on_progress)
        for row in rows:
            _require_fields(row, ("prefix", "inter_rate", "intra_rate"),
                            f"GET {path}", method="GET", path=path)
        fields = ("prefix", "inter_rate", "intra_rate", "indeterminate_rate",
                  "connect_fee", "init_duration", "increment", "grace_time")
        return [{name: row.get(name) for name in fields} for row in rows]

    def _export_deck_rows(self, deck_id: int, *, on_progress=None) -> list[dict]:
        started = time.perf_counter()
        response = self._request(
            "POST", f"rate-decks/{deck_id}/rates/export", params={"search": ""},
            json={}, retry=False, timeout=60)
        body = self._json_body(response, f"POST rate-decks/{deck_id}/rates/export",
                               method="POST", path=f"rate-decks/{deck_id}/rates/export")
        job_id = body.get("id")
        if not job_id:
            raise _contract_error(f"POST rate-decks/{deck_id}/rates/export",
                                  "export job response is missing 'id'",
                                  method="POST", path=f"rate-decks/{deck_id}/rates/export")
        deadline = time.monotonic() + max(1, int(config.RATES_EXPORT_TIMEOUT_SECONDS))
        job: dict = {}
        while True:
            poll_path = f"jobs/{job_id}"
            poll = self._request("GET", poll_path, timeout=60)
            job = self._json_body(poll, f"GET jobs/{job_id}", method="GET", path=poll_path)
            if "state" not in job and "status" not in job:
                raise _contract_error(f"GET jobs/{job_id}",
                                      "response is missing the 'state' field",
                                      method="GET", path=poll_path)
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
        path = f"carrier-trunks/{trunk_id}"
        response = self._request("PATCH", path, json={field: deck_id})
        status = getattr(response, "status_code", 200)
        if status not in (200, 201, 204):
            text = _response_text(response)
            kind = ("login_html" if _looks_like_html(response)
                    else classify_status(status))
            raise PortalContractError(
                f"assign deck {deck_id} to trunk {trunk_id} failed "
                f"({status}): {text[:300]}",
                action=f"assign deck {deck_id} to trunk {trunk_id}", method="PATCH",
                path=path, status=status, kind=kind, detail=text[:300])
        try:
            body = response.json() if status != 204 else {}
        except ValueError:
            return {}
        if body is None:
            return {}
        _require_mapping(body, f"assign deck {deck_id} to trunk {trunk_id}",
                         method="PATCH", path=path, status=status)
        return body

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
        status = getattr(response, "status_code", None)
        if status not in (200, 201):
            if status == 409 or status in self.RETRY_STATUS:
                recovered = self._recover_created_deck(name)
                if recovered is not None:
                    return recovered
            text = _response_text(response)
            kind = ("login_html" if _looks_like_html(response)
                    else classify_status(status))
            raise PortalContractError(f"create deck failed ({status}): {text[:300]}",
                                      action="create deck", method="POST", path="rate-decks",
                                      status=status, kind=kind, detail=text[:300])
        body = self._json_body(response, "create deck", method="POST", path="rate-decks")
        _require_int_field(body, "id", "create deck", method="POST", path="rate-decks",
                           status=status)
        _require_str_field(body, "name", "create deck", method="POST", path="rate-decks",
                           status=status)
        if ("reload_pushed" in body and body["reload_pushed"] is not None
                and not isinstance(body["reload_pushed"], bool)):
            raise _contract_error("create deck", "field 'reload_pushed' must be a boolean",
                                  method="POST", path="rate-decks", status=status)
        return body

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
        path = f"rate-decks/{deck_id}"
        response = self._request("DELETE", path)
        status = getattr(response, "status_code", 200)
        if status in (200, 204):
            return True
        text = _response_text(response)
        kind = ("login_html" if _looks_like_html(response)
                else classify_status(status))
        raise PortalContractError(f"delete deck {deck_id} failed ({status}): {text[:300]}",
                                  action=f"delete deck {deck_id}", method="DELETE",
                                  path=path, status=status, kind=kind, detail=text[:300])

    def upload_rate_deck(self, deck_id: int, csv_path) -> dict:
        """Upload a converted CSV via the async import job; poll until done."""
        path = Path(csv_path)
        endpoint = f"rate-decks/{deck_id}/rates/import"
        upload_url = self._url(endpoint)

        def post_once():
            with open(path, "rb") as handle:
                return self.session.post(
                    upload_url,
                    files={"file": (path.name, handle, "text/csv")},
                    timeout=300,
                )

        def failure(error, *, kind=None, status=None, extra=None) -> dict:
            result: dict = {"ok": False, "deck_id": deck_id, "error": str(error)}
            if kind:
                result["kind"] = kind
            if status is not None:
                result["status"] = status
            if extra:
                result.update(extra)
            return result

        try:
            response = post_once()
        except requests.RequestException as exc:
            return failure(exc, kind=classify_exception(exc))

        if getattr(response, "status_code", None) == 401:
            # The session expired before the import was accepted. A 401 was not applied, so
            # re-authenticate and replay the multipart POST exactly once.
            try:
                self.login()
                response = post_once()
            except (requests.RequestException, RuntimeError) as exc:
                return failure(exc, kind=classify_exception(exc),
                               extra={"url": upload_url})

        url = getattr(response, "url", upload_url)
        status = getattr(response, "status_code", None)
        if status != 202:
            text = _response_text(response)
            kind = "login_html" if _looks_like_html(response) else classify_status(status)
            return failure(text[:300], kind=kind, status=status,
                           extra={"url": url, "deck_id": deck_id})
        try:
            job = self._json_body(response, "upload rate deck", method="POST",
                                  path=endpoint)
        except RuntimeError as exc:
            return failure(exc, kind=classify_exception(exc), extra={"url": url})
        if "id" not in job:
            return failure("upload rate deck: response is missing the 'id' field",
                           kind="schema", extra={"url": url})
        job_id = job["id"]

        deadline = time.time() + 900
        while time.time() < deadline:
            poll_path = f"jobs/{job_id}"
            try:
                current = self._json_body(
                    self._request("GET", poll_path), f"poll job {job_id}",
                    method="GET", path=poll_path)
            except (requests.RequestException, RuntimeError) as exc:
                return failure(exc, kind=classify_exception(exc),
                               extra={"url": url, "job_id": job_id})
            if "state" not in current or not isinstance(current.get("state"), str):
                return failure(
                    f"poll job {job_id}: response is missing the 'state' field",
                    kind="schema", extra={"url": url, "job_id": job_id})
            state = current.get("state")
            has_errors_file = bool(current.get("has_errors_file"))
            if state == "done":
                result = current.get("result")
                if not isinstance(result, dict):
                    return failure(f"import job {job_id}: result is not an object",
                                   kind="schema",
                                   extra={"url": url, "job_id": job_id})
                missing = [name for name in ("imported", "errors") if name not in result]
                if missing:
                    return failure(
                        f"import job {job_id}: result is missing {', '.join(missing)}",
                        kind="schema", extra={"url": url, "job_id": job_id})
                try:
                    imported = int(result.get("imported") or 0)
                    errors = int(result.get("errors") or 0)
                except (TypeError, ValueError) as exc:
                    return failure(f"import job {job_id}: numeric result field invalid: {exc}",
                                   kind="schema", extra={"url": url, "job_id": job_id})
                outcome: dict = {
                    "ok": errors == 0, "url": url, "deck_id": deck_id, "job_id": job_id,
                    "imported": imported, "errors": errors,
                    "has_errors_file": has_errors_file,
                }
                if errors:
                    outcome["error"] = f"{errors:,} rate(s) rejected by the switch"
                return outcome
            if state in ("failed", "cancelled", "error"):
                return {"ok": False, "url": url, "deck_id": deck_id, "job_id": job_id,
                        "state": state, "error": current.get("message", ""),
                        "has_errors_file": has_errors_file}
            time.sleep(2)
        return {"ok": False, "url": url, "deck_id": deck_id, "job_id": job_id,
                "error": "import job timed out"}
