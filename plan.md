# Dummy — Rate Deck Automation Engine: Master Architectural Plan & Single Source of Truth

> **Document Status:** Authoritative Master Plan & Single Source of Truth  
> **Last Updated:** November 2026  
> **Target Environment:** Windows-Local Desktop (Primary) & Linux Container/VPS (Server-Ready)

---

## 1. Executive Purpose & Business Context

**Dummy** is an automated rate-deck processing and provisioning engine for **Instacall**, an interconnected telecommunications carrier. 

Upstream carriers transmit rate decks (CSV, XLSX, ZIP, and web download links) containing anywhere from 5,000 to ~250,000 rows. Today, rate updates require manual handling on the SBC switch portal ([https://switchportal.instacall.digital](https://switchportal.instacall.digital)). Dummy fully automates this workflow:

```
Carrier Deck (Drop in inbox/ or Email) 
  ──> Ingest & Archive 
  ──> Match Carrier Trunk 
  ──> Vectorized Conversion to 10-Column Template 
  ──> Strict Telecom Validation (NPANXX, Jump Limits) 
  ──> Step 1: Upload Rate Deck to Switch (Safe, No Billing Impact) 
  ──> Step 2: Assign Deck to Trunk (Live Billing / Gated or Scheduled UTC)
  ──> Automated Rollback Snapshot & Audit Log
```

---

## 2. Hard Telecom & Safety Rules (Non-Negotiable)

1. **Development Test Trunk:** **`BTCL TNT TRUNK`** (Trunk ID `87`). Live testing is strictly restricted to this trunk. No automated writes may target any other trunk without explicit human approval.
2. **Dry-Run by Default:** Every write action defaults to dry-run simulation. Actual modifications to the switch require an explicit commit action from the dashboard or `--commit` on the CLI.
3. **Approval Gating:** A trunk must be explicitly approved (`approved = 1`) by an operator before live deck assignment is permitted.
4. **Exact Rate Precision (Zero Floating-Point Drift):** Rates must be processed and stored as **exact text strings** (`dtype=str` in pandas). Never parse rates as Python `float` or write formatted floats back. Use Python `Decimal` strictly for numerical comparisons.
5. **Canonical 10-Column Output Template:**
   ```
   prefix,destination,inter_rate,intra_rate,indeterminate_rate,connect_fee,init_duration,increment,grace_time,effective_date
   ```
   - `destination`: Literal `"NANPA"`.
   - `indeterminate_rate`: If omitted by carrier, `indeterminate_rate = MAX(inter_rate, intra_rate)` (compared as `Decimal`, outputting the exact original string of the larger value).
   - `connect_fee`: Carrier value if present, else `"0"`.
   - `init_duration` / `increment`: Carrier value if present, else default `"12"` and `"6"`.
   - `grace_time`: Carrier value if present, else empty string `""` (blank).
   - `effective_date`: Normalized to ISO `YYYY-MM-DD` if present in file or email; otherwise blank.
6. **Deck Naming Standard:**
   - Format: `[Carrier] [Trunk] [MM/DD/YYYY]` (e.g. `BTCL TNT 11/14/2026`).
   - Trailing `"TRUNK"` or `"Trunk"` is stripped from the trunk name before appending the date.
   - Filenames for converted decks replace slashes with underscores (`BTCL TNT 11_14_2026.csv`).
7. **Two-Step Provisioning Separation:**
   - **Step 1 (Upload):** Creates the deck with `"lrn_billing": true` and imports the rate CSV. Allowed on any trunk because it creates an isolated, unassigned deck with zero billing impact.
   - **Step 2 (Assign):** Points the carrier trunk's active routing to the uploaded rate deck. Strictly gated behind human trunk approval and developer guards.
8. **Rollback Guarantee:** Before assigning a deck to a trunk, the engine snapshots the trunk's currently active `rate_deck_id`. The operator can instantly rollback with one click if unexpected billing anomalies arise.

---

## 3. Switch Portal API Integration (Verified)

All switch interaction occurs directly over the JSON REST API (`/api/admin/v1/...`). Web scraping and Playwright browser emulation are completely decommissioned.

* **Base URL:** `https://switchportal.instacall.digital`
* **Authentication:** `POST /api/admin/v1/session/login` with `{"username": "...", "password": "..."}`. Returns session cookies (`__Host-nx_adm`) and Bearer token.
* **Carriers Discovery:** `GET /api/admin/v1/carriers`
* **Trunks Discovery:** `GET /api/admin/v1/carrier-trunks?limit=1000` (provides `id`, `name`, `tech_prefix`, `enabled`, and current `rate_deck_id`).
* **Rate Decks List:** `GET /api/admin/v1/rate-decks`
* **Create Deck:** `POST /api/admin/v1/rate-decks`
  ```json
  {
    "name": "BTCL TNT 11/14/2026",
    "type": "carrier",
    "currency": "USD",
    "mode": "npanxx",
    "description": "BTCL TNT",
    "enabled": true,
    "lrn_billing": true
  }
  ```
* **Upload Rates (Async Import):** `POST /api/admin/v1/rate-decks/{deck_id}/rates/import` (multipart CSV). Returns `202 Accepted` with `job.id`.
* **Poll Import Status:** `GET /api/admin/v1/jobs/{job_id}` until `state == "done"`. Verifies `errors == 0`.
* **Assign Deck to Trunk:** `PATCH /api/admin/v1/carrier-trunks/{trunk_id}` with `{"rate_deck_id": deck_id}`.
* **Verify Assignment:** Read trunk cost-deck badge or `rate_deck_id` to confirm exact match.
* **Rollback Assignment:** `PATCH /api/admin/v1/carrier-trunks/{trunk_id}` with `{"rate_deck_id": previous_deck_id}`.
* **Delete / Orphan Cleanup:** `DELETE /api/admin/v1/rate-decks/{deck_id}`. Automatically removes unassigned decks created by failed uploads.

---

## 4. UI/UX Design: Simple, Minimalist & Beautiful Dashboard

The dashboard is the primary interface for operators. It must be clean, elegant, distraction-free, and visually transparent.

### 4.1 Aesthetic & Visual Principles
* **Design Language:** Modern Scandinavian minimalism — subtle borders (`1px solid #E2E8F0`), generous whitespace, refined typography (Inter / system sans-serif), and soft elevation shadows.
* **Color Palette:**
  - **Canvas & Surface:** Light stone / slate background (`#F8FAFC`), crisp white cards (`#FFFFFF`).
  - **Primary Brand / Action:** Deep Indigo (`#4F46E5`), Hover Indigo (`#4338CA`).
  - **Status Accents:**
    - `Ready / Dry-Run`: Soft Emerald (`#ECFDF5` bg, `#059669` text)
    - `Uploaded`: Soft Cyan (`#ECFEFF` bg, `#0891B2` text)
    - `Assigned`: Soft Violet (`#F5F3FF` bg, `#7C3AED` text)
    - `Needs Action / Mappings`: Soft Amber (`#FFFBEB` bg, `#D97706` text)
    - `Error / Failed`: Soft Rose (`#FFF1F2` bg, `#E11D48` text)
* **Dark Console Live Drawer:** Bottom-anchored or overlay console (`#0F172A` dark slate) streaming real-time log lines with Monospace font (`JetBrains Mono` / `Consolas`) during background actions (Scan, Convert, Upload, Assign). Automatically dismisses or collapses upon job completion.

### 4.2 Dashboard Layout & Information Architecture

```
┌─────────────────────────────────────────────────────────────────────────────────┐
│  INSTACALL  •  Dummy Rate Deck Engine                     [Sync Trunks] [Scan]  │
├─────────────────────────────────────────────────────────────────────────────────┤
│                                                                                 │
│   [ 12 Total ]   [ 3 Mapped ]   [ 4 Dry-Run ]   [ 2 Uploaded ]   [ 3 Assigned ] │
│                                                                                 │
├─────────────────────────────────────────────────────────────────────────────────┤
│  INCOMING & STAGED RATE DECKS                          [ Search... ] [ Filter ▾]│
│  ┌───────────────────────────────────────────────────────────────────────────┐  │
│  │ File Name          Carrier / Trunk    Effective Date   Status    Actions  │  │
│  ├───────────────────────────────────────────────────────────────────────────┤  │
│  │ BLC_Q4_Nov12.csv   Nuso / NOS PLAT    11/12/2026       Dry-Run   [Upload] │  │
│  │ Fractel_Deluxe.csv Fractel / Deluxe   11/15/2026       Uploaded  [Assign] │  │
│  │ Mystery_Decks.csv  (Select Trunk ▾)   Needs Date       Needs Map [Fix AI] │  │
│  │ BTCL_TNT_1114.csv  BTCL TNT TRUNK     11/14/2026       Assigned  [Verify] │  │
│  └───────────────────────────────────────────────────────────────────────────┘  │
│                                                                                 │
├─────────────────────────────────────────────────────────────────────────────────┤
│  SWITCH TRUNKS INVENTORY (52 Trunks)                   [ Filter Approved Only ] │
│  ┌───────────────────────────────────────────────────────────────────────────┐  │
│  │ Trunk Name         Carrier    Prefix    Cost Deck           Write Status  │  │
│  ├───────────────────────────────────────────────────────────────────────────┤  │
│  │ BTCL TNT TRUNK     BTCL       6060      BTCL TNT 11/02/2026  Dev Trunk    │  │
│  │ DW USA CONVO 6060  DW Telco   6060      CONVO 11/01/2026     [Approve]    │  │
│  └───────────────────────────────────────────────────────────────────────────┘  │
│                                                                                 │
├─────────────────────────────────────────────────────────────────────────────────┤
│  ACTIVITY & AUDIT TRAIL (Last 20 Actions)                                       │
│  • 10:42 UTC - Assigned deck 'BTCL TNT 11/14/2026' (ID 188) to trunk 87        │
│  • 10:40 UTC - Uploaded deck 'BTCL TNT 11/14/2026' (ID 188, 205,862 rates)     │
└─────────────────────────────────────────────────────────────────────────────────┘
```

### 4.3 Key Interactive UX Features
1. **Per-Row Contextual Actions:**
   - Unmapped row ➔ Dropdown with fuzzy-matched suggestions + "Save Mapping" button.
   - Missing date row ➔ Inline date picker prefilled with filename date hint + "Apply".
   - Mapped row ➔ "Convert" button.
   - Converted row ➔ "Upload to Deck" button (shows exact deck name preview).
   - Uploaded row ➔ "Assign to Trunk" button + "Schedule" button + "Redo" button.
   - Assigned row ➔ "Verify" button + "Rollback" button.
2. **Safety Confirmation Modals:**
   - Clicking "Upload" or "Assign" triggers a concise confirmation showing Trunk Name, Target Deck Name, Row Count, and Effective Date before issuing switch requests.
3. **Scheduled UTC Activation Widget:**
   - On uploaded rows, operators can pick a future UTC activation date/time. The background scheduler automatically wires the deck at that exact minute without operator presence.

---

## 5. Unified System Architecture & Unified State Machine

The previous duality between System A (`orchestrator.py`, `pending` table) and System B (`engine.py`, `deck_jobs` table) is unified into a single coherent system.

### 5.1 Unified State Machine (`deck_jobs`)

```mermaid
stateDiagram-v2
    [*] --> received: Dropped in inbox/ or Received via IMAP
    
    received --> needs_mapping: Trunk or columns unknown
    received --> needs_date: Effective date missing
    received --> dry_run: Auto-mapped & Validated Clean
    received --> validation_error: Invalid prefixes or bad rates
    received --> needs_review: Rate jump >20% or row drop >5%
    
    needs_mapping --> dry_run: Operator / AI maps columns
    needs_date --> dry_run: Operator applies date
    needs_review --> dry_run: Operator acknowledges warnings
    
    dry_run --> uploading: Operator clicks "Upload"
    uploading --> uploaded: Switch creates deck & imports rates
    uploading --> failed: Switch import error (Auto orphan cleanup)
    
    uploaded --> dry_run: Redo Upload (Deletes unassigned deck)
    uploaded --> scheduled: Operator sets UTC activation time
    scheduled --> assigning: Scheduled time arrived
    uploaded --> assigning: Operator clicks "Assign"
    
    assigning --> assigned: Trunk patched & cost badge verified
    assigning --> failed: Trunk patch failed
    
    assigned --> rolled_back: Operator clicks "Rollback"
```

---

## 6. Target Project Structure

```
Dummy/
├── .env.example
├── .gitignore
├── README.md
├── plan.md                       # Single Source of Truth (This File)
├── AGENTS.md                     # Telecom Business Specs & Locked Rules
├── ARCHITECTURE.md               # Historical Working Context & Architecture Log
├── DEPLOY.md                     # Deployment Guide (Windows Desktop & Linux VPS)
├── Dockerfile                    # Containerization for VPS Deployment
├── docker-compose.yml            # Unified Compose (App + Caddy TLS)
├── start.bat                     # Double-click launcher for Windows desktop
├── requirements.txt              # Production dependencies
│
├── dummy/                        # Unified Python Application
│   ├── __init__.py
│   ├── config.py                 # Central environment & path settings
│   ├── cli.py                    # Unified CLI command suite (dummyctl)
│   │
│   ├── domain/                   # Pure Telecom Domain Logic (Zero Network I/O)
│   │   ├── cleaner.py            # Messy CSV/XLSX/ZIP reader, BOM & comment stripping
│   │   ├── mapper.py             # 10-column canonical template mapping & MAX rates
│   │   ├── validator.py          # 7-digit NPANXX, positive rates, jump & drop checks
│   │   └── matcher.py            # Rapidfuzz tech prefix & trunk name matching
│   │
│   ├── adapters/                 # Ingestion & External Integrations
│   │   ├── portal.py             # Switch REST API client (login, decks, import, trunks)
│   │   ├── mailbox.py            # IMAP client & forward header unwrapping
│   │   ├── directory.py          # Local inbox drop folder watcher
│   │   ├── ai_mapping.py         # Bounded DeepSeek column mapping heuristics
│   │   └── notify.py             # Outbound alerts (Console, SMTP, Webhooks)
│   │
│   ├── storage/                  # SQLite Persistence & Migrations
│   │   ├── database.py           # SQLite connection, WAL mode, transaction context
│   │   └── repository.py         # Unified query & state repository
│   │
│   ├── services/                 # Business Workflows
│   │   ├── pipeline.py           # Pipeline service (clean -> map -> validate)
│   │   ├── provisioning.py       # Switch provisioning (upload, assign, verify, rollback)
│   │   └── scheduler.py          # UTC activation scheduler service
│   │
│   └── web/                      # Minimalist Modern Web Interface
│       ├── app.py                # FastAPI ASGI application with lifespan management
│       ├── routes.py             # Dashboard, API, SSE console streaming endpoints
│       ├── static/               # Minimalist CSS, JS, Favicon
│       └── templates/            # Minimalist Jinja2 templates (dashboard.html, console.html)
│
├── tests/                        # Comprehensive Pytest Suite
│   ├── conftest.py               # Shared offline test fixtures & mock switch
│   ├── fixtures/                 # Real carrier decks (BLC, Fractel, CONVO, ANI)
│   ├── test_domain.py            # Cleaner, mapper, and validator tests
│   ├── test_provisioning.py      # Upload, assign, verify, and rollback tests
│   └── test_web.py               # API and dashboard tests (ASGI transport)
│
├── inbox/                        # Drop folder for incoming rate decks (Git-ignored)
└── data/                         # Persistent runtime files (Git-ignored)
    ├── dummy.db                  # Primary SQLite Database (WAL mode)
    ├── trunks.csv                # Local cache of switch trunks inventory
    ├── archive/                  # Immutable storage of raw original rate decks
    └── audit.jsonl               # Append-only JSONL audit log
```

---

## 7. Unified Database Schema (`dummy.db`)

```sql
PRAGMA journal_mode=WAL;
PRAGMA busy_timeout=5000;

-- Carriers on switch
CREATE TABLE IF NOT EXISTS carriers (
    carrier_id INTEGER PRIMARY KEY,
    carrier_name TEXT NOT NULL
);

-- Trunks on switch
CREATE TABLE IF NOT EXISTS trunks (
    trunk_id INTEGER PRIMARY KEY,
    carrier_id INTEGER NOT NULL REFERENCES carriers(carrier_id),
    trunk_name TEXT NOT NULL,
    tech_prefix TEXT DEFAULT '',
    status TEXT DEFAULT 'Active',
    cost_deck TEXT DEFAULT '',
    approved INTEGER DEFAULT 0,
    approved_at TEXT,
    approved_by TEXT,
    header_aliases TEXT DEFAULT '{}',
    name_aliases TEXT DEFAULT '[]'
);

-- Carrier sender email domains for routing
CREATE TABLE IF NOT EXISTS carrier_senders (
    domain TEXT PRIMARY KEY,
    carrier_id INTEGER NOT NULL REFERENCES carriers(carrier_id)
);

-- Unified rate deck processing jobs
CREATE TABLE IF NOT EXISTS deck_jobs (
    job_id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_type TEXT NOT NULL,           -- 'directory', 'email', 'manual'
    source_id TEXT UNIQUE NOT NULL,      -- Hash of file or email Message-ID
    file_path TEXT NOT NULL,
    file_name TEXT NOT NULL,
    trunk_id INTEGER REFERENCES trunks(trunk_id),
    status TEXT NOT NULL,                -- 'received','needs_mapping','needs_date','dry_run',
                                         -- 'validation_error','needs_review','uploaded','assigned','rolled_back'
    effective_date TEXT,                 -- ISO YYYY-MM-DD
    date_hint TEXT,
    date_source TEXT DEFAULT 'none',
    rows INTEGER DEFAULT 0,
    changes INTEGER DEFAULT 0,
    converted_path TEXT,
    suggested_aliases TEXT,
    validation_issues TEXT DEFAULT '[]',
    
    -- Provisioning metadata
    deck_id INTEGER,
    deck_name TEXT,
    deck_created_at TEXT,
    previous_deck_id INTEGER,            -- Snapshot of trunk's prior deck for rollback
    scheduled_at_utc TEXT,               -- ISO UTC timestamp for future activation
    assigned_at TEXT,
    notes TEXT,
    
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- Append-only audit trail
CREATE TABLE IF NOT EXISTS audit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER,
    trunk_id INTEGER,
    event TEXT NOT NULL,                 -- 'scan','convert','upload','assign','rollback','approve'
    actor TEXT NOT NULL,                 -- 'operator', 'scheduler', 'cli'
    details TEXT NOT NULL,               -- JSON payload
    created_at TEXT NOT NULL
);
```

---

## 8. Implementation Roadmap

### Phase 1 — Immediate Stabilization & Test Unfreezing
- Eliminate unconditional thread start on module import in [engine_web.py](file:///G:/Workspace/Learn_Dev/Dummy/engine_web.py#L886).
- Transition tests from Starlette `TestClient` to `httpx.AsyncClient(transport=ASGITransport(app=app))` to prevent Windows loopback socket deadlocks in sandboxed/offline environments.
- Verify `pytest` runs completely green and finishes in <20s.

### Phase 2 — Database Schema Consolidation
- Deploy unified SQLite schema with migration check.
- Deprecate separate `pending` table; map all workflow operations to `deck_jobs`.
- Create clean repository class in `dummy/storage/repository.py`.

### Phase 3 — Core Pipeline & Provisioning Unification
- Consolidate [engine.py](file:///G:/Workspace/Learn_Dev/Dummy/engine.py) and [orchestrator.py](file:///G:/Workspace/Learn_Dev/Dummy/orchestrator.py) into unified services (`dummy/services/pipeline.py`, `dummy/services/provisioning.py`).
- Implement one-click **Rollback Assignment** restoring `previous_deck_id`.
- Ensure deck naming strictly enforces `[Carrier] [Trunk] [MM/DD/YYYY]` with trailing "TRUNK" stripped.

### Phase 4 — Minimalist & Beautiful Dashboard Delivery
- Upgrade `templates/engine.html` and styling into the clean, minimalist aesthetic described in Section 4.
- Integrate intuitive per-row actions, live streaming console drawer, confirmation modals, and the UTC scheduler widget.
- Unify [launcher.py](file:///G:/Workspace/Learn_Dev/Dummy/launcher.py) / [start.bat](file:///G:/Workspace/Learn_Dev/Dummy/start.bat) to launch the refined UI directly.

### Phase 5 — Deployment Modernization (Docker & VPS)
- Update [Dockerfile](file:///G:/Workspace/Learn_Dev/Dummy/Dockerfile) and [docker-compose.yml](file:///G:/Workspace/Learn_Dev/Dummy/docker-compose.yml) to deploy the unified application.
- Prune obsolete [parse.py](file:///G:/Workspace/Learn_Dev/Dummy/parse.py) and remove unused dependencies from [requirements.txt](file:///G:/Workspace/Learn_Dev/Dummy/requirements.txt).
- Live verification of upload, assign, and rollback on `BTCL TNT TRUNK`.

---

## 9. Verification & Quality Gates

1. **Deterministic Conversion Proof:**
   - Real carrier fixtures (`BLC`, `Fractel`, `CONVO`, `Dial World 6060`, `ANI`) must convert cleanly.
   - Exact text string rate preservation: `assert converted_df["inter_rate"].tolist() == original_inter_rates`.
   - NPANXX 7-digit normalization must be verified.
2. **Provisioning Isolation Proof:**
   - Step 1 (Upload) creates deck and verifies rates via `/jobs/{id}` polling without altering trunk routing.
   - Failed upload triggers immediate `delete_rate_deck` orphan cleanup.
   - Step 2 (Assign) updates trunk routing and verifies cost-deck badge.
   - Rollback action restores the trunk's previous rate deck and confirms badge reversion.
3. **Automated Offline Test Suite:**
   - Entire test suite must run 100% offline with zero live portal or mailbox access, finishing in <25 seconds.
