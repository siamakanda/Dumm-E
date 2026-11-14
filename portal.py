"""requests-based client for the SBC switch portal's JSON admin API.

Replaces the old Playwright client. All portal-specific URLs live here.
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

    def __init__(self, headless: bool = True):
        # `headless` is kept for call-site compatibility; no browser is used anymore.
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
    PAGE_SIZE = 200

    def _paginate(self, path: str, key: str, params: dict | None = None) -> list[dict]:
        """Walk limit/offset pages - the API returns 50 per page unless asked otherwise."""
        items: list[dict] = []
        offset = 0
        while True:
            query = {**(params or {}), "limit": self.PAGE_SIZE, "offset": offset}
            body = self._request("GET", path, params=query).json()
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
        """All rate decks, normalized to the dict shape the engine expects."""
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

    def get_deck(self, deck_id: int) -> dict:
        return self._request("GET", f"rate-decks/{deck_id}").json()

    def get_trunk(self, trunk_id: int) -> dict:
        return self._request("GET", f"carrier-trunks/{trunk_id}").json()

    def find_deck_id(self, name: str) -> int | None:
        target = str(name).strip()
        ids = [d["deck_id"] for d in self.list_decks() if str(d["name"]).strip() == target]
        return max(ids) if ids else None

    def deck_is_assigned(self, deck_id: int) -> bool:
        return any(trunk.get("rate_deck_id") == deck_id for trunk in self.list_trunks())

    def trunk_deck(self, carrier_id: int, trunk_id: int) -> str:
        """The deck name currently assigned to the trunk (empty if none)."""
        for trunk in self.list_trunks(carrier_id):
            if str(trunk.get("id")) == str(trunk_id):
                deck_id = trunk.get("rate_deck_id")
                if not deck_id:
                    return ""
                try:
                    return str(self.get_deck(deck_id).get("name") or "")
                except Exception:
                    return ""
        return ""

    def existing_deck_id(self, carrier_id: int, trunk_id: int) -> int | None:
        name = self.trunk_deck(carrier_id, trunk_id)
        return self.find_deck_id(name) if name else None

    def scan_trunks(self) -> list[dict]:
        """All trunk rows across every carrier (feeds data/trunks.csv + store bootstrap)."""
        decks = {d["deck_id"]: d["name"] for d in self.list_decks()}
        rows = []
        for carrier in self.list_carriers():
            cid, cname = carrier.get("id"), carrier.get("name", "")
            for trunk in self.list_trunks(cid):
                deck_id = trunk.get("rate_deck_id")
                rows.append({
                    "carrier_id": cid,
                    "carrier_name": cname,
                    "trunk_id": trunk.get("id"),
                    "trunk_name": trunk.get("name", ""),
                    "prefix": trunk.get("tech_prefix") or "",
                    "status": "Active" if trunk.get("enabled") else "Disabled",
                    "cost_deck": decks.get(deck_id, ""),
                })
        return rows

    # ---- write -----------------------------------------------------------
    def create_rate_deck(self, name: str, *, description: str = "", lrn_billing: bool = True,
                         deck_type: str = "carrier", currency: str = "USD",
                         mode: str = "npanxx", enabled: bool = True) -> int:
        response = self._request("POST", "rate-decks", json={
            "name": name, "type": deck_type, "currency": currency, "mode": mode,
            "description": description or name, "enabled": enabled, "lrn_billing": lrn_billing,
        })
        if response.status_code not in (200, 201):
            raise RuntimeError(f"create deck failed ({response.status_code}): {response.text[:300]}")
        return int(response.json()["id"])

    def upload_rate_deck(self, deck_id: int, csv_path, *, effective_date: str | None = None,
                         replace: bool = True) -> dict:
        """Upload a converted CSV via the async import job; poll until done."""
        path = Path(csv_path)
        with open(path, "rb") as handle:
            response = self.session.post(
                self._url(f"rate-decks/{deck_id}/rates/import"),
                files={"file": (path.name, handle, "text/csv")},
                timeout=300,
            )
        if response.status_code != 202:
            return {"ok": False, "url": response.url, "deck_id": deck_id, "error": response.text[:300]}
        job = response.json()
        job_id = job["id"]
        deadline = time.time() + 900
        while time.time() < deadline:
            current = self._request("GET", f"jobs/{job_id}").json()
            state = current.get("state")
            if state == "done":
                result = current.get("result") or {}
                return {"ok": int(result.get("errors", 0)) == 0, "url": response.url,
                        "deck_id": deck_id, "job_id": job_id,
                        "imported": result.get("imported", 0), "errors": result.get("errors", 0)}
            if state in ("failed", "cancelled"):
                return {"ok": False, "url": response.url, "deck_id": deck_id, "job_id": job_id,
                        "state": state, "error": current.get("message", "")}
            time.sleep(2)
        return {"ok": False, "deck_id": deck_id, "job_id": job_id, "error": "import job timed out"}

    def delete_rate_deck(self, deck_id: int) -> bool:
        response = self._request("DELETE", f"rate-decks/{deck_id}")
        return response.status_code in (200, 204)

    def assign_deck_to_trunk(self, carrier_id: int, trunk_id: int, deck_id: int,
                             *, expect_name: str | None = None) -> dict:
        response = self._request("PATCH", f"carrier-trunks/{trunk_id}",
                                 json={"rate_deck_id": deck_id})
        current = self.trunk_deck(carrier_id, trunk_id)
        if response.status_code != 200:
            return {"ok": False, "cost_deck": current}
        ok = (not expect_name) or (expect_name.strip().lower() in current.strip().lower())
        return {"ok": ok, "cost_deck": current}

    # ---- files -----------------------------------------------------------
    def download_template(self, dest_dir=None) -> Path:
        """Write the switch's template CSV locally (the portal's PHP template URL is retired).

        The header matches ``mapper.TEMPLATE_COLUMNS``; the switch import maps columns by name.
        """
        dest_dir = Path(dest_dir) if dest_dir else config.DATA_DIR
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / "rate_template_npanxx.csv"
        dest.write_text(
            "prefix,destination,inter_rate,intra_rate,indeterminate_rate,"
            "connect_fee,init_duration,increment,grace_time,effective_date\n",
            encoding="utf-8",
        )
        return dest
