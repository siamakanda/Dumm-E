"""D6 web: mapping editor/learning flow, Learning page, Audit page."""
import datetime as dt
import pathlib
import re
import sys

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import config
import db
import directory
import job_runner
import jobs
import learning
from webapp import security
from webapp.app import create_app

PASSWORD_HASH = security.hash_password("s3cret")
TOKEN_RE = re.compile(r'name="csrf_token" value="([^"]+)"')

UNKNOWN_CSV = (
    "ColA,ColB,ColC,ColStart,ColInit,ColInc\n"
    "1201200,$0.12,$0.15,2027-01-01,12,6\n"
    "1201201,$0.20,$0.25,2027-01-01,12,6\n"
)
MAP_FORM = {
    "map_prefix": "ColA", "map_inter_rate": "ColB", "map_intra_rate": "ColC",
    "map_indeterminate_rate": "", "map_connect_fee": "",
    "map_init_duration": "ColInit", "map_increment": "ColInc",
    "map_grace_time": "", "map_effective_date": "ColStart",
    "strip_currency": "1", "rate_scale": "0.01",
}


class _DirPortal:
    def list_carriers(self):
        return [{"id": 59, "name": "BTCL Test Carrier"},
                {"id": 60, "name": "Other Carrier"}]

    def list_trunks(self):
        return [{"id": 87, "carrier_id": 59, "name": "BTCL TNT TRUNK",
                 "rate_deck_id": 203},
                {"id": 88, "carrier_id": 60, "name": "OTHER TRUNK",
                 "rate_deck_id": 204}]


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


def _seed():
    directory.sync_trunks(_DirPortal(), now="2026-12-15T10:00:00Z")


def _job(tmp_path, name="unknown.csv", trunk_id=87, csv_text=UNKNOWN_CSV, process=True):
    _seed()
    job_id = jobs.create_job(trunk_id=trunk_id)
    path = tmp_path / name
    path.write_text(csv_text, encoding="utf-8")
    jobs.add_file(job_id, role="original", path=str(path), sha256="x" * 64,
                  size_bytes=len(csv_text), original_name=name)
    if process:
        job_runner.process_job(job_id)
    return job_id


def _post_mapping(client, job_id, *, remember=True, extra=None, csrf=None):
    page = client.get(f"/jobs/{job_id}/mapping")
    data = {"csrf_token": csrf or _token(page.text), **MAP_FORM}
    if remember:
        data["remember"] = "1"
    if extra is not None:
        data.update(extra)
    return client.post(f"/jobs/{job_id}/mapping", data=data)


# --- mapping editor ---------------------------------------------------------

def test_mapping_tab_and_page_render(client, tmp_path):
    job_id = _job(tmp_path)
    assert jobs.get_job(job_id)["status"] == "needs_input"
    _login(client)

    detail = client.get(f"/jobs/{job_id}").text
    assert f"/jobs/{job_id}/mapping" in detail and "Mapping" in detail

    page = client.get(f"/jobs/{job_id}/mapping")
    assert page.status_code == 200
    html = page.text
    assert "Column mapping" in html
    assert "ColA" in html and "ColB" in html and "ColStart" in html
    assert 'name="map_prefix"' in html and 'name="map_intra_rate"' in html
    assert "Remember this mapping across all trunks" in html
    assert not re.search(r"<script(?![^>]*\bsrc=)", html)
    assert not re.search(r"\sstyle=", html)


def test_mapping_preview_endpoint_applies_transforms(client, tmp_path):
    job_id = _job(tmp_path)
    _login(client)
    query = ("map_prefix=ColA&map_inter_rate=ColB&map_intra_rate=ColC"
             "&map_init_duration=ColInit&map_increment=ColInc"
             "&map_effective_date=ColStart&strip_currency=1&rate_scale=0.01")

    preview = client.get(f"/jobs/{job_id}/partial/mapping-preview?{query}")
    assert preview.status_code == 200
    assert "1201200" in preview.text and "NANPA" in preview.text
    assert "0.0012" in preview.text and "0.0015" in preview.text

    missing = client.get(f"/jobs/{job_id}/partial/mapping-preview"
                         "?map_prefix=ColA&map_inter_rate=ColB")
    assert "Map the required target" in missing.text

    bad_scale = client.get(
        f"/jobs/{job_id}/partial/mapping-preview?"
        + query.replace("rate_scale=0.01", "rate_scale=nope"))
    assert "rate scale" in bad_scale.text


def test_mapping_with_remember_teaches_the_next_identical_file(client, tmp_path):
    first = _job(tmp_path, "first.csv")
    _login(client)

    saved = _post_mapping(client, first, remember=True)
    assert saved.status_code == 303
    assert jobs.get_job(first)["status"] == "needs_input"
    assert jobs.events_for(first)[-1]["action"] == "mapping_saved"
    profiles = learning.list_profiles()
    assert len(profiles) == 1
    profile = profiles[0]
    assert profile["carrier_id"] == 1 and profile["active"] == 1
    assert profile["column_map"]["prefix"] == "ColA"
    assert profile["transforms"] == {"strip_currency": True, "rate_scale": "0.01"}

    token = _token(client.get(f"/jobs/{first}").text)
    assert client.post(f"/jobs/{first}/process",
                       data={"csrf_token": token}).status_code == 303
    assert job_runner.process_job(first) == "ready_for_review"
    converted = next(f for f in jobs.list_files(first) if f["role"] == "converted")
    assert "1201200,NANPA,0.0012,0.0015,0.0015" in pathlib.Path(
        converted["path"]).read_text(encoding="utf-8")

    global_aliases = learning.list_global_aliases()
    assert {g["target"] for g in global_aliases} == {
        "prefix", "inter_rate", "intra_rate", "init_duration", "increment", "effective_date"}
    second = _job(tmp_path, "second.csv")
    assert job_runner.process_job(second) == "ready_for_review"

    page = client.get("/learning")
    assert page.status_code == 200
    assert "Global column aliases" in page.text
    assert "prefix&lt;-ColA" in page.text or "prefix<-ColA" in page.text
    assert "ColA" in page.text
    assert f"/jobs/{first}" in page.text
    token = _token(page.text)
    assert client.post(f"/learning/profile/{profile['id']}/toggle",
                       data={"csrf_token": token}).status_code == 303
    assert learning.get_profile(profile["id"])["active"] == 0

    # Global column aliases still apply across all trunks after the carrier profile is off.
    third = _job(tmp_path, "third.csv")
    assert job_runner.process_job(third) == "ready_for_review"

    for alias in learning.list_global_aliases():
        assert client.post(f"/learning/global-alias/{alias['id']}/toggle",
                           data={"csrf_token": token}).status_code == 303
    assert all(not alias["active"] for alias in learning.list_global_aliases())
    fourth = _job(tmp_path, "fourth.csv")
    assert job_runner.process_job(fourth) == "needs_input"

    # Re-enabling the carrier profile matches the exact layout again.
    assert client.post(f"/learning/profile/{profile['id']}/toggle",
                       data={"csrf_token": token}).status_code == 303
    fifth = _job(tmp_path, "fifth.csv")
    assert job_runner.process_job(fifth) == "ready_for_review"


def test_mapping_without_remember_applies_to_this_job_only(client, tmp_path):
    first = _job(tmp_path, "first.csv")
    _login(client)

    assert _post_mapping(client, first, remember=False).status_code == 303
    assert jobs.get_job(first)["status"] == "needs_input"

    assert learning.list_profiles() == []
    assert jobs.get_job(first)["column_map_json"]
    token = _token(client.get(f"/jobs/{first}").text)
    assert client.post(f"/jobs/{first}/process",
                       data={"csrf_token": token}).status_code == 303
    assert job_runner.process_job(first) == "ready_for_review"
    second = _job(tmp_path, "second.csv")
    assert job_runner.process_job(second) == "needs_input"


def test_unchanged_mapping_on_ready_job_marks_reprocess_needed(client, tmp_path):
    job_id = _job(tmp_path)
    _login(client)
    assert _post_mapping(client, job_id, remember=False).status_code == 303
    token = _token(client.get(f"/jobs/{job_id}").text)
    assert client.post(f"/jobs/{job_id}/process",
                       data={"csrf_token": token}).status_code == 303
    assert job_runner.process_job(job_id) == "ready_for_review"
    jobs.save_diff(job_id, {
        "active_deck_id": 203,
        "counts": {"prefix_count": 2, "active_prefix_count": 0, "new": 2,
                   "removed": 0, "increase": 0, "decrease": 0, "unchanged": 0},
        "avg_change_pct": None, "billing_terms_changed": 0,
        "computed_at": "2026-12-15T10:00:00Z"}, [])

    same = _post_mapping(client, job_id, remember=False)
    assert same.status_code == 303
    assert jobs.get_job(job_id)["status"] == "ready_for_review"
    assert jobs.get_diff_summary(job_id) is not None
    event = jobs.events_for(job_id)[-1]
    assert event["action"] == "mapping_saved"
    assert '"reprocess_needed": false' in event["details_json"]

    changed = _post_mapping(client, job_id, remember=False,
                            extra={"map_inter_rate": "ColC", "map_intra_rate": "ColB"})
    assert changed.status_code == 303
    job = jobs.get_job(job_id)
    assert job["status"] == "ready_for_review"
    assert jobs.reprocess_needed(job, jobs.list_files(job_id))
    assert jobs.get_diff_summary(job_id) is not None
    assert '"reprocess_needed": true' in jobs.events_for(job_id)[-1]["details_json"]


def test_mapping_validation_errors(client, tmp_path):
    job_id = _job(tmp_path)
    _login(client)

    missing = _post_mapping(client, job_id,
                            extra={"map_prefix": "", "map_inter_rate": ""})
    assert missing.status_code == 400
    assert "Map the required target" in missing.text

    bad_scale = _post_mapping(client, job_id, extra={"rate_scale": "-1"})
    assert bad_scale.status_code == 400
    assert "rate scale" in bad_scale.text

    unknown = _post_mapping(client, job_id, extra={"map_prefix": "Nope"})
    assert unknown.status_code == 400
    assert "Unknown source column" in unknown.text
    assert jobs.get_job(job_id)["status"] == "needs_input"
    assert learning.list_profiles() == []


def test_mapping_without_a_carrier_is_still_remembered_globally(client, tmp_path):
    _seed()
    conn = db.connect()
    try:
        with conn:
            conn.execute(
                "INSERT OR REPLACE INTO trunks"
                " (id, carrier_id, name, active_deck_id, synced_at)"
                " VALUES (89, NULL, 'NO CARRIER TRUNK', NULL, '2026-12-15T10:00:00Z')")
    finally:
        conn.close()
    job_id = _job(tmp_path, trunk_id=89)
    _login(client)

    response = _post_mapping(client, job_id, remember=True)

    assert response.status_code == 303
    assert learning.list_profiles() == []
    assert learning.list_global_aliases()
    # The learned column names also apply on a carrier-scoped trunk with the same layout.
    second = _job(tmp_path, "second.csv", trunk_id=87)
    assert job_runner.process_job(second) == "ready_for_review"


def test_mapping_guard_on_terminal_status_and_csrf(client, tmp_path):
    job_id = _job(tmp_path)
    _login(client)
    token = _token(client.get(f"/jobs/{job_id}/mapping").text)
    assert client.post(f"/jobs/{job_id}/mapping", data=MAP_FORM).status_code == 403

    jobs.transition(job_id, "failed", action="reject", failure_reason="x")
    jobs.transition(job_id, "approved", action="x")
    response = _post_mapping(client, job_id, csrf=token)
    assert response.status_code == 409
    assert "can no longer be edited" in response.text


# --- Learning page ----------------------------------------------------------

def test_learning_page_aliases_and_global_prevention(client):
    _seed()
    _login(client)
    page = client.get("/learning")
    assert page.status_code == 200
    assert "Trunk aliases" in page.text and "Remember an alias" in page.text
    assert "never global" in page.text
    token = _token(page.text)

    global_attempt = client.post("/learning/aliases", data={
        "csrf_token": token, "alias": "BTCL", "trunk_id": "87",
        "carrier_id": "", "sender_domain": ""})
    assert global_attempt.status_code == 400
    assert "never global" in global_attempt.text
    assert learning.list_aliases() == []

    created = client.post("/learning/aliases", data={
        "csrf_token": token, "alias": "  BTCL  TNT ", "trunk_id": "87",
        "carrier_id": "1", "sender_domain": ""})
    assert created.status_code == 303
    by_id = {a["id"]: a for a in learning.list_aliases()}
    assert len(by_id) == 1
    alias = next(iter(by_id.values()))
    assert alias["alias"] == "btcl tnt" and alias["carrier_id"] == 1
    assert alias["active"] == 1

    domain_created = client.post("/learning/aliases", data={
        "csrf_token": token, "alias": "INBOUND", "trunk_id": "87",
        "carrier_id": "", "sender_domain": "Carrier.COM"})
    assert domain_created.status_code == 303
    domains = [a for a in learning.list_aliases() if a["sender_domain"]]
    assert domains and domains[0]["sender_domain"] == "carrier.com"

    page = client.get("/learning")
    assert "btcl tnt" in page.text and "carrier: BTCL Test Carrier" in page.text
    assert "domain: carrier.com" in page.text
    token = _token(page.text)
    assert client.post(f"/learning/alias/{alias['id']}/toggle",
                       data={"csrf_token": token}).status_code == 303
    assert learning.get_alias(alias["id"])["active"] == 0
    assert client.post("/learning/alias/99999/toggle",
                       data={"csrf_token": token}).status_code == 404
    assert client.post(f"/learning/alias/{alias['id']}/toggle").status_code == 403


def test_learning_page_flags_review_needed(client):
    _seed()
    failed_job = jobs.create_job(status="failed", trunk_id=87)
    learning.save_alias(alias="Alias", trunk_id=87, carrier_id=1,
                        confirmed_by="admin", source_job_id=failed_job)
    learning.save_profile(carrier_id=1, headers=["ColA", "ColB", "ColC"],
                          column_map={"prefix": "ColA", "inter_rate": "ColB",
                                      "intra_rate": "ColC"},
                          confirmed_by="admin", source_job_id=failed_job)
    _login(client)

    page = client.get("/learning")

    assert page.text.count("review needed") == 2


# --- Audit page -------------------------------------------------------------

def _audit_events():
    first = jobs.create_job(actor="alice", trunk_id=87)
    jobs.transition(first, "ready_for_review", action="processed", actor="system")
    jobs.log_event(first, "mapping_saved", actor="admin")
    second = jobs.create_job(actor="bob", trunk_id=87)
    return first, second


def test_audit_page_lists_events_and_filters(client):
    _seed()
    first, second = _audit_events()
    _login(client)

    page = client.get("/audit")
    assert page.status_code == 200
    html = page.text
    assert "Job events" in html
    assert "created" in html and "processed" in html and "mapping_saved" in html
    assert "alice" in html and "bob" in html
    assert f"/jobs/{first}" in html and f"/jobs/{second}" in html

    by_job = client.get(f"/audit?job={first}")
    assert f"/jobs/{first}" in by_job.text
    assert f"/jobs/{second}" not in by_job.text

    by_actor = client.get("/audit?actor=alice")
    assert "alice" in by_actor.text
    assert "mapping_saved" not in by_actor.text

    by_action = client.get("/audit?action=processed")
    assert "processed" in by_action.text
    assert "mapping_saved" not in by_action.text

    today = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
    ranged = client.get(f"/audit?date_from={today}&date_to={today}")
    assert f"/jobs/{first}" in ranged.text
    future = client.get("/audit?date_from=2099-01-01&date_to=2099-01-02")
    assert "No events match" in future.text

    bad = client.get("/audit?date_from=nope")
    assert "valid date" in bad.text


def test_audit_page_paginates(client, monkeypatch):
    from webapp.routes import audit as audit_route

    monkeypatch.setattr(audit_route, "AUDIT_PAGE_SIZE", 2)
    _seed()
    _audit_events()
    _login(client)

    first = client.get("/audit")
    second = client.get("/audit?page=2")

    assert "Page 1 of 2" in first.text
    assert "Page 2 of 2" in second.text


def test_learning_and_audit_pages_have_no_inline_script_or_style(client):
    _seed()
    _audit_events()
    _login(client)
    for path in ("/learning", "/audit"):
        html = client.get(path).text
        assert not re.search(r"<script(?![^>]*\bsrc=)", html)
        assert not re.search(r"\sstyle=", html)
