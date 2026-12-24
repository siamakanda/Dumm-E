"""D1 web screens: queue filters/polling, trunks sync, upload/archive/duplicates."""
import hashlib
import json
import pathlib
import re
import sys

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import commands
import config
import deck_ownership
import directory
import job_runner
import jobs
from webapp import security
from webapp.app import create_app

PASSWORD_HASH = security.hash_password("s3cret")
TOKEN_RE = re.compile(r'name="csrf_token" value="([^"]+)"')
CSV = b"Prefix,Inter Rate,Intra Rate\n1201200,0.001,0.001\n"


class _DirPortal:
    def list_carriers(self):
        return [{"id": 59, "name": "BTCL Test Carrier"}]

    def list_trunks(self):
        return [{"id": 87, "carrier_id": 59, "name": "BTCL TNT TRUNK",
                 "rate_deck_id": 203}]


def _seed_trunk():
    directory.sync_trunks(_DirPortal(), now="2026-12-15T10:00:00Z")


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setattr(config, "WEB_USERNAME", "admin")
    monkeypatch.setattr(config, "WEB_PASSWORD_HASH", PASSWORD_HASH)
    monkeypatch.setattr(config, "WEB_SECRET_KEY", "test-secret-key")
    monkeypatch.setattr(config, "WEB_COOKIE_SECURE", False)
    monkeypatch.setattr(security, "login_throttle", security.LoginThrottle())
    return create_app()


@pytest.fixture
def client(app):
    return TestClient(app, follow_redirects=False)


def _token(html: str) -> str:
    match = TOKEN_RE.search(html)
    assert match, "no csrf_token field in the page"
    return match.group(1)


def _login(client) -> None:
    page = client.get("/login")
    response = client.post("/login", data={
        "username": "admin", "password": "s3cret", "csrf_token": _token(page.text)})
    assert response.status_code == 303


def _upload(client, token, *, files, trunk_id="87", confirm=None, **extra):
    data = {"trunk_id": trunk_id, "csrf_token": token, **extra}
    if confirm is not None:
        data["confirm_duplicate"] = confirm
    return client.post("/upload", data=data, files=files)


# --- queue ------------------------------------------------------------------

def test_queue_lists_jobs_in_attention_order(client):
    _login(client)
    received = jobs.create_job(status="received")
    ready = jobs.create_job(status="ready_for_review")
    needs = jobs.create_job(status="needs_input")

    page = client.get("/queue?sort=attention")

    assert page.status_code == 200
    html = page.text
    assert f"#{needs}" in html and f"#{ready}" in html and f"#{received}" in html
    assert html.index(f"#{needs}") < html.index(f"#{ready}") < html.index(f"#{received}")


def test_queue_sort_modes_show_chronological_and_attention_orders(client):
    _login(client)
    ready = jobs.create_job(status="ready_for_review")   # id1
    received = jobs.create_job(status="received")        # id2
    needs = jobs.create_job(status="needs_input")        # id3

    newest = client.get("/queue").text
    assert newest.index(f"#{needs}") < newest.index(f"#{received}") < newest.index(f"#{ready}")
    assert 'name="sort"' in newest and "Newest first" in newest

    oldest = client.get("/queue?sort=oldest").text
    assert oldest.index(f"#{ready}") < oldest.index(f"#{received}") < oldest.index(f"#{needs}")

    attention = client.get("/queue?sort=attention").text
    assert attention.index(f"#{needs}") < attention.index(f"#{ready}") < attention.index(
        f"#{received}")
    assert "View progress" in newest

    partial = client.get("/queue/partial/rows?sort=oldest")
    assert "sort=oldest" in partial.text


def test_queue_filters_and_partial_poll(client):
    _login(client)
    _seed_trunk()
    received = jobs.create_job(status="received", trunk_id=87)
    ready = jobs.create_job(status="ready_for_review", trunk_id=87)
    jobs.add_file(ready, role="original", path="/x", sha256="1", size_bytes=1,
                  original_name="golden-deck.csv")

    filtered = client.get("/queue?status=ready_for_review")
    assert filtered.status_code == 200
    assert f"#{ready}" in filtered.text and f"#{received}" not in filtered.text

    searched = client.get("/queue?q=golden")
    assert f"#{ready}" in searched.text and f"#{received}" not in searched.text

    partial = client.get("/queue/partial/rows?status=ready_for_review")
    assert partial.status_code == 200
    assert "<html" not in partial.text
    assert 'id="queue-rows"' in partial.text
    assert 'hx-trigger="every 10s [canPoll()]"' in partial.text
    assert "status=ready_for_review" in partial.text


def test_queue_paginates(client, monkeypatch):
    from webapp.routes import queue as queue_module

    monkeypatch.setattr(queue_module, "PAGE_SIZE", 2)
    _login(client)
    ids = [jobs.create_job(status="received") for _ in range(3)]

    first = client.get("/queue")
    assert "Page 1 of 2" in first.text
    second = client.get("/queue?page=2")
    assert "Page 2 of 2" in second.text
    shown_first = {i for i in ids if f"#{i}" in first.text}
    shown_second = {i for i in ids if f"#{i}" in second.text}
    assert len(shown_first) == 2 and len(shown_second) == 1
    assert shown_first.isdisjoint(shown_second)


# --- trunks -----------------------------------------------------------------

def test_trunks_page_sync_button_enqueues_command(client):
    _login(client)
    empty = client.get("/trunks")
    assert empty.status_code == 200
    assert "No trunks synced yet" in empty.text

    token = _token(empty.text)
    assert client.post("/trunks/sync").status_code == 403
    response = client.post("/trunks/sync", data={"csrf_token": token})
    assert response.status_code == 303 and response.headers["location"] == "/trunks"

    pending = commands.list_all()
    assert len(pending) == 1
    assert pending[0]["kind"] == "sync_trunks"
    assert pending[0]["status"] == commands.PENDING
    assert pending[0]["requested_by"] == "admin"

    _seed_trunk()
    listed = client.get("/trunks")
    assert "BTCL TNT TRUNK" in listed.text
    assert "203" in listed.text


# --- upload -----------------------------------------------------------------

def test_upload_creates_job_and_archives_the_file(client):
    _seed_trunk()
    _login(client)
    page = client.get("/upload")
    assert "Choose a trunk" in page.text

    response = _upload(client, _token(page.text),
                       files=[("files", ("deck.csv", CSV, "text/csv"))])

    assert response.status_code == 303
    location = response.headers["location"]
    assert location.startswith("/jobs/")
    assert "?notice=" not in location
    job_id = int(location.split("?", 1)[0].rsplit("/", 1)[1])

    job = jobs.get_job(job_id)
    assert job["status"] == "received"
    assert job["source"] == "upload"
    assert job["trunk_id"] == 87
    files = jobs.list_files(job_id)
    assert len(files) == 1
    assert files[0]["original_name"] == "deck.csv"
    assert files[0]["sha256"] == hashlib.sha256(CSV).hexdigest()
    stored = pathlib.Path(files[0]["path"])
    assert stored.is_file()
    assert stored.read_bytes() == CSV
    assert stored.is_relative_to(pathlib.Path(config.ARCHIVE_DIR))

    queue_page = client.get("/queue")
    assert f"#{job_id}" in queue_page.text
    detail = client.get(f"/jobs/{job_id}")
    assert detail.status_code == 200
    assert "Preparing deck" in detail.text
    files_page = client.get(f"/jobs/{job_id}/files")
    assert "deck.csv" in files_page.text


def test_upload_multiple_files_attach_to_one_job(client):
    _seed_trunk()
    _login(client)
    token = _token(client.get("/upload").text)
    files = [
        ("files", ("a.csv", b"Prefix,Inter Rate,Intra Rate\n1201200,0.001,0.001\n", "text/csv")),
        ("files", ("b.csv", b"Prefix,Inter Rate,Intra Rate\n1201201,0.002,0.002\n", "text/csv")),
    ]

    response = _upload(client, token, files=files)

    assert response.status_code == 303
    all_jobs = jobs.list_jobs()
    assert len(all_jobs) == 1
    assert len(jobs.list_files(all_jobs[0]["id"])) == 2


def test_upload_rejects_bad_extension(client):
    _seed_trunk()
    _login(client)
    token = _token(client.get("/upload").text)

    response = _upload(client, token,
                       files=[("files", ("virus.exe", b"MZ...", "application/octet-stream"))])

    assert response.status_code == 400
    assert "unsupported file type" in response.text
    assert jobs.list_jobs() == []


def test_upload_rejects_oversize(client, monkeypatch):
    _seed_trunk()
    _login(client)
    monkeypatch.setattr(config, "MAX_UPLOAD_MB", 1)
    token = _token(client.get("/upload").text)

    response = _upload(client, token,
                       files=[("files", ("big.csv", b"x" * (1024 * 1024 + 1), "text/csv"))])

    assert response.status_code == 400
    assert "larger than" in response.text
    assert jobs.list_jobs() == []
    archive = pathlib.Path(config.ARCHIVE_DIR)
    assert not archive.exists() or not any(p.is_file() for p in archive.rglob("*"))


def test_upload_cleans_up_archived_files_when_job_creation_fails(client, monkeypatch):
    from webapp.routes import upload as upload_routes

    _seed_trunk()
    raw_client = TestClient(client.app, follow_redirects=False, raise_server_exceptions=False)
    _login(raw_client)
    token = _token(raw_client.get("/upload").text)

    def boom(*_args, **_kwargs):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(upload_routes, "_create_upload_job", boom)
    response = _upload(raw_client, token,
                       files=[("files", ("deck.csv", CSV, "text/csv"))])

    assert response.status_code == 500
    assert list(pathlib.Path(config.ARCHIVE_DIR).rglob("*.csv")) == []


def test_upload_validates_trunk(client):
    _login(client)
    token = _token(client.get("/upload").text)

    missing = _upload(client, token, trunk_id="",
                      files=[("files", ("deck.csv", CSV, "text/csv"))])
    assert missing.status_code == 400
    assert "Choose a trunk" in missing.text

    unknown = _upload(client, token, trunk_id="999",
                      files=[("files", ("deck.csv", CSV, "text/csv"))])
    assert unknown.status_code == 400
    assert "Choose a trunk" in unknown.text


def test_duplicate_upload_prompts_then_confirm_creates_another(client):
    _seed_trunk()
    _login(client)
    token = _token(client.get("/upload").text)
    first = _upload(client, token, files=[("files", ("deck.csv", CSV, "text/csv"))])
    first_id = int(first.headers["location"].split("?", 1)[0].rsplit("/", 1)[1])

    prompt = _upload(client, token, files=[("files", ("deck.csv", CSV, "text/csv"))])
    assert prompt.status_code == 200
    assert "already uploaded" in prompt.text
    assert f"#{first_id}" in prompt.text
    assert len(jobs.list_jobs()) == 1

    confirmed = _upload(client, token, files=[("files", ("deck.csv", CSV, "text/csv"))],
                        confirm="1")
    assert confirmed.status_code == 303
    assert len(jobs.list_jobs()) == 2


# --- job detail + smoke -----------------------------------------------------

def test_missing_job_is_a_404_page(client):
    _login(client)
    response = client.get("/jobs/999")

    assert response.status_code == 404
    assert "Job not found" in response.text


def test_dashboard_page_labels_and_nav(client):
    _login(client)

    html = client.get("/dashboard").text

    assert "<h1>Rate Activation Tasks</h1>" in html
    assert "Rate Activation Tasks" in html
    assert "task(s)" in html
    assert 'href="/dashboard" aria-current="page"' in html
    assert 'href="/dashboard"' in html and ">Dashboard</span>" in html
    assert 'href="/upload"' in html and ">Upload a Deck</span>" in html
    assert client.get("/queue").status_code == 200          # old URL still resolves


def test_upload_page_prefills_billing_cycle_and_trunk_hint(client):
    class HintPortal(_DirPortal):
        def get_deck(self, deck_id):
            return {"id": deck_id, "billing_cycle": "6/6"}

    directory.sync_trunks(HintPortal(), now="2026-12-15T10:00:00Z")
    _login(client)
    html = client.get("/upload").text

    assert "<h1>Upload a Deck</h1>" in html
    assert 'value="12/6"' in html
    assert 'data-default="12/6"' in html
    assert 'data-billing-cycle="6/6"' in html
    assert 'data-billing-cycle-source="portal"' in html
    assert 'id="billing-cycle-badge"' in html and 'id="billing-cycle-hint"' in html
    assert 'name="effective_date_source"' in html
    js = pathlib.Path(config.ROOT / "webapp/static/app.js").read_text(encoding="utf-8")
    assert "dateFromFilename" in js and "billingCycle" in js
    assert "effective_date_source" in js
    assert "From Current Deck" in js and "From Trunk History" in js
    assert "-second increments." in js


def test_upload_suggests_confirmed_job_cycle_over_portal_default(client):
    class HintPortal(_DirPortal):
        def get_deck(self, deck_id):
            return {"id": deck_id, "billing_cycle": "6/6"}

    directory.sync_trunks(_DirPortal(), now="2026-12-14T10:00:00Z")
    job_id = jobs.create_job(status="active", trunk_id=87)
    jobs.update_job_fields(job_id, switch_deck_id=203, billing_cycle="12/6",
                           billing_cycle_confirmed=1)
    deck_ownership.record(203, name="BTCL TNT 12/27/2026", job_id=job_id,
                          source="dashboard")
    directory.sync_trunks(HintPortal(), now="2026-12-24T10:00:00Z")
    _login(client)

    html = client.get("/upload").text

    assert 'data-billing-cycle="12/6"' in html
    assert 'data-billing-cycle-source="job"' in html
    assert 'data-billing-cycle="6/6"' not in html


def test_upload_derives_a_filename_date_as_a_hint_provenance(client):
    _seed_trunk()
    _login(client)
    token = _token(client.get("/upload").text)

    response = _upload(
        client, token,
        files=[("files", ("ANI_10_28_2026_rates.csv", CSV, "text/csv"))])

    assert response.status_code == 303
    job = jobs.list_jobs()[0]
    assert job["effective_date"] == "2026-10-28"
    assert job["effective_date_source"] == "filename_hint"
    extracted = {item["field"]: item for item in json.loads(job["extracted_json"])}
    assert extracted["effective_date"]["source"] == "filename_hint"


def test_upload_operator_date_and_blank_date_provenance(client):
    _seed_trunk()
    _login(client)
    token = _token(client.get("/upload").text)

    explicit = _upload(
        client, token,
        files=[("files", ("deck.csv", CSV, "text/csv"))],
        effective_date="2026-12-01", effective_date_source="operator")
    assert explicit.status_code == 303
    job = jobs.list_jobs()[-1]
    assert job["effective_date"] == "2026-12-01"
    assert job["effective_date_source"] == "operator"

    token2 = _token(client.get("/upload").text)
    hinted = _upload(
        client, token2,
        files=[("files", ("rates_11_01_2026.csv",
                          CSV + b"1201300,0.002,0.002\n", "text/csv"))],
        effective_date="2026-11-01", effective_date_source="filename_hint")
    assert hinted.status_code == 303
    hinted_job = jobs.list_jobs()[-1]
    assert hinted_job["effective_date"] == "2026-11-01"
    assert hinted_job["effective_date_source"] == "filename_hint"

    token3 = _token(client.get("/upload").text)
    blank = _upload(
        client, token3,
        files=[("files", ("deck2.csv",
                          CSV + b"1201301,0.002,0.002\n", "text/csv"))])
    assert blank.status_code == 303
    blank_job = jobs.list_jobs()[-1]
    assert blank_job["effective_date"] is None and blank_job["effective_date_source"] is None


def test_remove_one_source_file_from_a_task(client):
    _seed_trunk()
    _login(client)
    token = _token(client.get("/upload").text)
    csv_a = b"Prefix,Inter Rate,Intra Rate\n1201200,0.001,0.001\n"
    csv_b = b"Prefix,Inter Rate,Intra Rate\n1201201,0.002,0.002\n"
    created = _upload(client, token, files=[
        ("files", ("a.csv", csv_a, "text/csv")),
        ("files", ("b.csv", csv_b, "text/csv")),
    ])
    assert created.status_code == 303
    job_id = int(created.headers["location"].split("?", 1)[0].rsplit("/", 1)[1])
    originals = [f for f in jobs.list_files(job_id) if f["role"] == "original"]
    assert len(originals) == 2
    first = originals[0]
    assert job_runner.process_job(job_id) == "ready_for_review"
    page = client.get(f"/jobs/{job_id}/upload").text
    assert "Remove file" in page
    removed = client.post(
        f"/jobs/{job_id}/files/{first['id']}/remove",
        data={"csrf_token": _token(page)})
    assert removed.status_code == 303
    assert removed.headers["location"] == f"/jobs/{job_id}/upload?notice=file_removed"
    remaining = [f for f in jobs.list_files(job_id) if f["role"] == "original"]
    assert len(remaining) == 1
    assert not pathlib.Path(first["path"]).exists()

    last = client.post(
        f"/jobs/{job_id}/files/{remaining[0]['id']}/remove",
        data={"csrf_token": _token(client.get(f"/jobs/{job_id}/upload").text)})
    assert last.status_code == 400
    assert "Cannot remove the last source file" in last.text


def test_every_job_page_renders_for_every_status(client):
    _login(client)
    for status in jobs.STATUSES:
        job_id = jobs.create_job(status=status)
        response = client.get(f"/jobs/{job_id}")
        assert response.status_code == 200, status
        assert not re.search(r"<script(?![^>]*\bsrc=)", response.text)
        assert not re.search(r"\sstyle=", response.text)

    queue = client.get("/queue")
    assert queue.status_code == 200
    for page in ("/upload", "/trunks", "/queue"):
        html = client.get(page).text
        assert not re.search(r"<script(?![^>]*\bsrc=)", html)
        assert not re.search(r"\sstyle=", html)


def test_dashboard_summary_cards_count_task_states(client):
    _login(client)
    jobs.create_job(status="needs_input")
    jobs.create_job(status="needs_input")
    jobs.create_job(status="failed")
    jobs.create_job(status="ready_for_review")
    jobs.create_job(status="scheduled")
    jobs.create_job(status="active")

    html = client.get("/dashboard").text

    assert "2 needs input · 1 failed" in html
    assert "Awaiting your approval" in html
    assert "1 scheduled · 1 active" in html
    assert 'class="summary-grid"' in html
    assert "Deck tasks" in html


def test_dashboard_empty_and_filtered_empty_states_differ(client):
    _login(client)

    empty = client.get("/dashboard").text
    assert "No rate decks yet" in empty
    assert "Upload first deck" in empty
    assert "No tasks match these filters" not in empty

    jobs.create_job(status="needs_input")
    filtered = client.get("/dashboard?q=does-not-exist").text
    assert "No tasks match these filters" in filtered
    assert "Clear filters" in filtered
