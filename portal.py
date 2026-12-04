"""requests-based client for the SBC switch portal's JSON admin API.

All portal-specific URLs live here and nowhere else.
"""
from __future__ import annotations

import time
from pathlib import Path

import requests

import config


class Portal:
    """Thin requests wrapper around the switch portal's JSON admin API."""

    RETRY_STATUS = frozenset({500, 502, 503, 504})
    RETRY_ATTEMPTS = 3
    PAGE_SIZE = 200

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
        self.login()
        return self

    def __exit__(self, *exc) -> None:
        self.session.close()

    # ---- low-level -------------------------------------------------------
    def _url(self, path: str) -> str:
        return f"{config.BASE_URL}/api/admin/v1/{path.lstrip('/')}"

    def _request(self, method: str, path: str, **kwargs) -> requests.Response:
        """HTTP call with a bounded retry for transient failures (5xx, connection, timeout)."""
        timeout = kwargs.pop("timeout", 60)
        url = self._url(path)
        last_error: Exception | None = None
        for attempt in range(self.RETRY_ATTEMPTS):
            try:
                response = self.session.request(method, url, timeout=timeout, **kwargs)
            except requests.RequestException as exc:
                last_error = exc
            else:
                if response.status_code not in self.RETRY_STATUS:
                    return response
                last_error = None
                if attempt == self.RETRY_ATTEMPTS - 1:
                    return response
            if attempt < self.RETRY_ATTEMPTS - 1:
                time.sleep(0.5 * (2 ** attempt))
        raise last_error if last_error else RuntimeError(f"{method} {path} failed")

    def login(self) -> dict:
        response = self._request(
            "POST", "session/login",
            json={"username": config.USERNAME, "password": config.PASSWORD},
        )
        if response.status_code != 200:
            raise RuntimeError(f"Login failed ({response.status_code}): {response.text[:300]}")
        return response.json()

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

    def _paginate(self, path: str, key: str, params: dict | None = None) -> list[dict]:
        """Walk limit/offset pages - the API returns 50 per page unless asked otherwise."""
        items: list[dict] = []
        offset = 0
        while True:
            query = {**(params or {}), "limit": self.PAGE_SIZE, "offset": offset}
            body = self._json_body(self._request("GET", path, params=query), f"GET {path}")
            batch = body.get(key) or []
            items.extend(batch)
            if len(batch) < self.PAGE_SIZE:
                return items
            offset += len(batch)
            if len(items) > 50_000:              # runaway guard
                return items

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

    # ---- write -----------------------------------------------------------
    def assign_rate_deck(self, trunk_id: int, deck_id: int, *, inbound: bool = False,
                         trunk: dict | None = None) -> dict:
        """Point a trunk's cost deck at ``deck_id`` by PATCHing the full trunk body."""
        trunk = trunk if trunk is not None else self.get_trunk(trunk_id)
        payload = {key: value for key, value in trunk.items() if key not in ("id", "carrier_id")}
        payload["inbound_rate_deck_id" if inbound else "rate_deck_id"] = deck_id
        response = self._request("PATCH", f"carrier-trunks/{trunk_id}", json=payload)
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
        """Create a deck and return the raw API response (``id``, ``name``, ``reload_pushed``)."""
        response = self._request("POST", "rate-decks", json={
            "name": name, "type": deck_type, "currency": currency, "mode": mode,
            "description": description or name, "enabled": enabled, "lrn_billing": lrn_billing,
        })
        if response.status_code not in (200, 201):
            raise RuntimeError(f"create deck failed ({response.status_code}): {response.text[:300]}")
        return response.json()

    def delete_rate_deck(self, deck_id: int) -> bool:
        """Delete a deck (used only to clean up a deck whose upload failed)."""
        response = self._request("DELETE", f"rate-decks/{deck_id}")
        return response.status_code in (200, 204)

    def upload_rate_deck(self, deck_id: int, csv_path) -> dict:
        """Upload a converted CSV via the async import job; poll until done."""
        path = Path(csv_path)
        try:
            with open(path, "rb") as handle:
                response = self.session.post(
                    self._url(f"rate-decks/{deck_id}/rates/import"),
                    files={"file": (path.name, handle, "text/csv")},
                    timeout=300,
                )
        except requests.RequestException as exc:
            return {"ok": False, "deck_id": deck_id, "error": str(exc)}

        url = getattr(response, "url", self._url(f"rate-decks/{deck_id}/rates/import"))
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
            if state == "done":
                result = current.get("result") or {}
                errors = int(result.get("errors") or 0)
                return {"ok": errors == 0, "url": url,
                        "deck_id": deck_id, "job_id": job_id,
                        "imported": result.get("imported", 0), "errors": errors}
            if state in ("failed", "cancelled"):
                return {"ok": False, "url": url, "deck_id": deck_id, "job_id": job_id,
                        "state": state, "error": current.get("message", "")}
            time.sleep(2)
        return {"ok": False, "url": url, "deck_id": deck_id, "job_id": job_id,
                "error": "import job timed out"}
