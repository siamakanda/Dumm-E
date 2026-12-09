# SwitchPortal Admin API — Learnings

Base URL: `https://switchportal.instacall.digital`
API prefix: `/api/admin/v1`

## Authentication

The admin API accepts **either** a session cookie **or** a bearer API key. Without one of them every request returns `401`.

### Session login (username + password)

```http
POST /api/admin/v1/session/login
Content-Type: application/json

{ "username": "<PORTAL_USERNAME>", "password": "<PORTAL_PASSWORD>" }
```

Returns `200` with the user profile (id, name, email, permissions, features) and sets the cookie:

```
__Host-nx_adm=<token>; Path=/; HttpOnly; Secure; SameSite=Strict
```

The account must hold the `api.access` permission (and `api.create` for POST, `api.edit` for PUT/PATCH).

The portal is **not IP-restricted** (owner, 2026-12-09), so a VPS worker is not blocked by an
allowlist.

### API key (alternative)

Send `Authorization: Bearer nvx_adm_...`. The error hint when no auth is present:

```
"detail": "missing or malformed API key (expect: Authorization: Bearer nvx_adm_...)"
```

## Error format (RFC 7807)

Every error is `application/problem+json`:

```json
{
  "type": "about:blank",
  "title": "bad request",
  "status": 400,
  "detail": "prefix is required",
  "instance": "/admin/v1/rate-decks/199/rates",
  "request_id": "..."
}
```

## Rate deck — object shape

`GET /api/admin/v1/rate-decks/{id}` returns:

```json
{
  "id": 199,
  "name": "BTCL TNT RATE 11/14/2026",
  "type": "carrier",
  "currency": "USD",
  "mode": "npanxx",
  "description": "BTCL TNT RATE 11/14/2026",
  "enabled": true,
  "lrn_billing": true,
  "effective_date": "",
  "billing_cycle": "6/6",
  "rate_count": 242846,
  "prefix_count": 242846,
  "assigned_count": 0
}
```

- `type`: `carrier` | `customer`
- `mode`: `npanxx` (NPA-NXX prefix pairs)
- `rate_count` / `prefix_count`: number of rate rows in the deck

### List decks

`GET /api/admin/v1/rate-decks` → wrapped list:

```json
{ "limit": 50, "offset": 0, "rate-decks": [ ... ] }
```

### Create deck

`POST /api/admin/v1/rate-decks` with body:

```json
{
  "name": "BTCL TNT 11/14/2026",
  "type": "carrier",
  "currency": "USD",
  "mode": "npanxx",
  "description": "BTCL TNT 11/14/2026",
  "enabled": true,
  "lrn_billing": true
}
```

Returns `201` with a minimal confirmation:

```json
{ "id": 199, "name": "BTCL TNT 11/14/2026", "reload_pushed": true }
```

Naming convention: `[Carrier] [Trunk] [Date MM/DD/YYYY]`, e.g. `BTCL TNT 11/14/2026`.

## Rate row — object shape

`GET /api/admin/v1/rate-decks/{id}/rates` returns a paginated, wrapped list:

```json
{
  "limit": 100,
  "money": true,
  "offset": 0,
  "rate_deck_id": 199,
  "rates": [
    {
      "id": 34292879,
      "prefix": "1201200",
      "destination": "NANPA",
      "inter_rate": "0.000213",
      "intra_rate": "0.000213",
      "indeterminate_rate": "0.000213",
      "flat_rate": "0.000000",
      "connect_fee": "0.000000",
      "init_duration": 12,
      "increment": 6,
      "enabled": true,
      "grace_time": 0
    }
  ]
}
```

Pagination is `limit` / `offset` query params.

**Important type quirk:** money fields are returned as **strings** on GET (`"money": true` signals decimal-as-string), but must be sent as **numbers** on POST/PUT. Sending a string money value produces `400 "malformed JSON request body"`.

## Uploading rates — three methods

All under `/api/admin/v1/rate-decks/{id}/rates...`

### 1. CSV file import (async — best for bulk)

```http
POST /api/admin/v1/rate-decks/{id}/rates/import
Content-Type: multipart/form-data

file = <CSV file, max 100 MB>
```

Returns `202 Accepted` with a job handle:

```json
{
  "id": "081ff6d3c31684f8",
  "kind": "rate_import",
  "title": "Rate upload · BTCL TNT RATE 11/14/2026",
  "state": "queued",
  "phase": "",
  "done": 0,
  "total": 0,
  "percent": null,
  "message": "",
  "started_at": "2026-11-13T22:40:12Z",
  "finished_at": null,
  "result": {},
  "has_errors_file": false,
  "cancelable": true
}
```

Poll until `state == "done"`:

```http
GET /api/admin/v1/jobs/{job_id}
```

Final job object:

```json
{
  "id": "081ff6d3c31684f8",
  "kind": "rate_import",
  "title": "Rate upload · BTCL TNT RATE 11/14/2026",
  "state": "done",
  "phase": "import",
  "done": 1,
  "total": 1,
  "percent": 100,
  "message": "",
  "started_at": "2026-11-13T22:40:12Z",
  "finished_at": "2026-11-13T22:40:13Z",
  "result": {
    "deleted": 0,
    "effective_date": "2026-11-13",
    "errors": 0,
    "imported": 1,
    "mode": "npanxx",
    "replaced": false
  },
  "has_errors_file": false,
  "cancelable": false
}
```

`result.errors` > 0 means some rows failed. `has_errors_file` indicates an errors download is available.

#### CSV format

Dumm-E uploads exactly this header, and the live portal accepted it during imports:

```
prefix,destination,inter_rate,intra_rate,indeterminate_rate,connect_fee,init_duration,increment,grace_time,effective_date
```

Column → field mapping:

| CSV column           | Rate field            |
|----------------------|-----------------------|
| prefix               | prefix (required)     |
| destination          | destination           |
| inter_rate           | inter_rate            |
| intra_rate           | intra_rate            |
| indeterminate_rate   | indeterminate_rate    |
| connect_fee          | connect_fee           |
| init_duration        | init_duration (int)   |
| increment            | increment (int)       |
| grace_time           | grace_time (int)      |
| effective_date       | effective_date        |

The portal's historical/example documentation used a Title Case 9-column header
(`Prefix,Destination,Inter Rate,…`) without `effective_date`. That is not what Dumm-E sends;
the snake_case 10-column form above is the one used in live uploads.

Not present in the CSV but set by the import: `flat_rate` (default `0`), `enabled` (default `true`).

### 2. Single rate (sync)

```http
POST /api/admin/v1/rate-decks/{id}/rates
Content-Type: application/json

{ "prefix": "1201200", "destination": "NANPA", "inter_rate": 0.000213, ... }
```

- Only `prefix` is strictly required (a bare `{ "prefix": "..." }` succeeds).
- Money fields are **numbers** on POST.
- Returns `201`:

```json
{ "id": 34535729, "rate_deck_id": 199, "reload_pushed": true }
```

- Duplicate prefix → `409` `"prefix already exists in this deck"`.

### 3. Bulk JSON (sync)

```http
POST /api/admin/v1/rate-decks/{id}/rates/bulk
Content-Type: application/json

{ "rows": [ { "prefix": "...", "inter_rate": 0.001, ... }, ... ] }
```

- Field name is `rows` (an array of rate objects; money numeric).
- Returns `200` with a synchronous import result:

```json
{
  "deleted": 0,
  "effective_date": "2026-11-13",
  "errors": 0,
  "imported": 1,
  "mode": "npanxx",
  "rate_deck_id": 199,
  "reload_pushed": true,
  "replace_scheduled": "",
  "replaced": false
}
```

## Python example (login → upload CSV → poll)

```python
import os
import time

import requests

BASE = "https://switchportal.instacall.digital"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/157.0.0.0 Safari/537.36")

s = requests.Session()
s.headers.update({"accept": "application/json", "user-agent": UA, "origin": BASE})

# 1. login
s.post(BASE + "/api/admin/v1/session/login",
       json={"username": os.environ["PORTAL_USERNAME"],
             "password": os.environ["PORTAL_PASSWORD"]})

# 2. upload CSV (async)
with open("BTCL_TNT_TRUNK_11_06_2026_rates.csv", "rb") as f:
    resp = s.post(
        f"{BASE}/api/admin/v1/rate-decks/199/rates/import",
        files={"file": ("rates.csv", f, "text/csv")},
    )
job = resp.json()          # 202, has "id"
job_id = job["id"]

# 3. poll until done
while True:
    j = s.get(f"{BASE}/api/admin/v1/jobs/{job_id}").json()
    if j["state"] == "done":
        break
    time.sleep(1)

print(j["result"])  # {"imported": N, "errors": N, "replaced": bool, ...}
```

## Assigning a rate deck to a trunk

A trunk's assigned deck is the `rate_deck_id` field on the trunk object. `GET
/api/admin/v1/carrier-trunks/{id}` wraps it as `{owner, trunk}`:

```json
{
  "owner": {"id": 59, "name": "BTCL Test Carrier"},
  "trunk": {
    "id": 87,
    "name": "BTCL TNT TRUNK",
    "carrier_id": 59,
    "enabled": true,
    "rate_deck_id": 203,
    "inbound_rate_deck_id": null
  }
}
```

Assign with a **partial** PATCH — only the field that changes. Verified live: this returns `200`
with `{"id": 87, "reload_pushed": true, "updated_fields": 1}` and leaves every other trunk field
untouched (a full-body PATCH reports `updated_fields: 92` and risks clobbering concurrent edits):

```http
PATCH /api/admin/v1/carrier-trunks/87
Content-Type: application/json

{ "rate_deck_id": 412 }
```

For inbound trunks use `{"inbound_rate_deck_id": 412}` instead.

There is **no date/time field**, so the portal assigns immediately; Dumm-E CLI schedules the PATCH
itself (SQLite queue + hourly worker) at 00:00 UTC on the chosen date.

## Gotchas

- Money is numeric on write, string on read.
- The CSV import and bulk return `imported`/`errors` counts; single returns `id`.
- The import is **insert** (not upsert) by default — re-uploading the same prefixes duplicates rows (`replaced: false`).
- All requests need the session cookie (`__Host-nx_adm`) or the `Authorization: Bearer nvx_adm_...` header.
- Deck `199` (created during exploration) has the old name `BTCL TNT RATE 11/14/2026`; correct convention is `BTCL TNT 11/14/2026`. A few test prefixes were inserted while verifying: `9999999`, `7777777`, `7777776`, `7777775`.
