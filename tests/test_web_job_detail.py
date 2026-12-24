"""D2 job detail: status polling, Understood, Preview, Files/downloads, History."""
import hashlib
import json
import pathlib
import re
import sys

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import config
import directory
import job_runner
import jobs
from webapp import security
from webapp.app import create_app

PASSWORD_HASH = security.hash_password("s3cret")
TOKEN_RE = re.compile(r'name="csrf_token" value="([^"]+)"')

GOOD_CSV = (
    "Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur,Effective Date\n"
    "1201200,0.0070,0.0070,12,6,2027-01-01\n"
    "1201201,0.0020,0.0030,12,6,2027-01-01\n"
)
DUP_CSV = (
    "Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur,Effective Date\n"
    "1201200,0.001,0.001,12,6,2027-01-01\n"
    "1201200,0.002,0.002,12,6,2027-01-01\n"
)


class _Portal:
    def list_carriers(self):
        return [{"id": 59, "name": "BTCL Test Carrier"}]

    def list_trunks(self):
        return [{"id": 87, "carrier_id": 59, "name": "BTCL TNT TRUNK",
                 "rate_deck_id": 203}]


class _EvilPortal:
    def list_carriers(self):
        return [{"id": 59, "name": "<script>alert(1)</script>"}]

    def list_trunks(self):
        return [{"id": 87, "carrier_id": 59,
                 "name": 'Evil <img src=x onerror=alert(1)>', "rate_deck_id": 203}]


def _seed_trunk(portal=_Portal):
    directory.sync_trunks(portal(), now="2026-12-15T10:00:00Z")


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


def _make_job(tmp_path, csv_text=GOOD_CSV, name="deck.csv", *, process=True,
              portal=_Portal):
    _seed_trunk(portal)
    job_id = jobs.create_job(trunk_id=87)
    path = tmp_path / name
    path.write_text(csv_text, encoding="utf-8")
    jobs.add_file(job_id, role="original", path=str(path),
                  sha256=hashlib.sha256(csv_text.encode()).hexdigest(),
                  size_bytes=len(csv_text.encode()), original_name=name)
    if process:
        job_runner.process_job(job_id)
    return job_id


def _converted_file(job_id, index=0):
    return [f for f in jobs.list_files(job_id) if f["role"] == "converted"][index]


# --- Understood tab ---------------------------------------------------------

def test_understood_shows_extracted_fields_with_provenance(client, tmp_path):
    job_id = _make_job(tmp_path)
    _login(client)

    page = client.get(f"/jobs/{job_id}/upload")

    assert page.status_code == 200
    assert "What I Understood" not in page.text
    assert "Rate Deck Information" in page.text and "Upload Utility" in page.text
    assert "Single input form" not in page.text
    assert "Step 1" not in page.text
    assert "Merge setting" not in page.text and "Merge files" not in page.text
    assert "BTCL Test Carrier" in page.text
    assert "BTCL TNT TRUNK" in page.text
    assert "2027-01-01" in page.text
    assert "deck.csv" in page.text
    assert "Confirm billing cycle" in page.text
    assert f'href="/jobs/{job_id}/review"' in page.text


def test_saving_understood_does_not_requeue_and_audits(client, tmp_path):
    job_id = _make_job(tmp_path)
    _login(client)
    token = _token(client.get(f"/jobs/{job_id}/upload").text)

    response = client.post(f"/jobs/{job_id}/upload", data={
        "csrf_token": token, "trunk_id": "87", "effective_date": "2027-02-02",
        "billing_cycle": "6/6", "confirm_billing_cycle": "1"})

    assert response.status_code == 303
    assert response.headers["location"].endswith("?notice=inputs_changed")
    job = jobs.get_job(job_id)
    assert job["status"] == "ready_for_review"
    assert job["effective_date"] == "2027-02-02"
    assert job["billing_cycle"] == "6/6"
    assert job["billing_cycle_confirmed"] == 1
    assert jobs.reprocess_needed(job, jobs.list_files(job_id))
    events = jobs.events_for(job_id)
    assert events[-1]["action"] == "inputs_saved"
    assert events[-1]["actor"] == "admin"
    assert events[-1]["from_status"] == "ready_for_review"
    assert events[-1]["to_status"] == "ready_for_review"
    assert '"reprocess_needed": true' in events[-1]["details_json"]


def test_confirmation_only_understood_save_keeps_ready_and_diff(client, tmp_path):
    job_id = _make_job(tmp_path)
    jobs.update_job_fields(job_id, billing_cycle_confirmed=0)
    jobs.save_diff(job_id, {
        "active_deck_id": 203,
        "counts": {"prefix_count": 2, "active_prefix_count": 2, "new": 0,
                   "removed": 0, "increase": 0, "decrease": 0, "unchanged": 2},
        "avg_change_pct": None, "billing_terms_changed": 0,
        "computed_at": "2026-12-15T10:00:00Z"}, [])
    _login(client)
    token = _token(client.get(f"/jobs/{job_id}/upload").text)

    response = client.post(f"/jobs/{job_id}/upload", data={
        "csrf_token": token, "trunk_id": "87", "effective_date": "2027-01-01",
        "billing_cycle": "12/6", "confirm_billing_cycle": "1"})

    assert response.status_code == 303
    assert response.headers["location"].endswith("?notice=inputs_unchanged")
    job = jobs.get_job(job_id)
    assert job["status"] == "ready_for_review"
    assert job["billing_cycle_confirmed"] == 1
    assert jobs.get_diff_summary(job_id) is not None
    assert not jobs.reprocess_needed(job, jobs.list_files(job_id))
    event = jobs.events_for(job_id)[-1]
    assert event["action"] == "inputs_saved"
    assert event["from_status"] == "ready_for_review"
    assert event["to_status"] == "ready_for_review"
    assert '"reprocess_needed": false' in event["details_json"]


def test_received_job_shows_conversion_progress(client, tmp_path):
    job_id = _make_job(tmp_path, process=False)
    jobs.set_job_progress(job_id, "running", stage="converting", position=1, total=2)
    _login(client)

    page = client.get(f"/jobs/{job_id}")
    assert page.status_code == 200
    assert "Converting deck" in page.text
    assert "file" in page.text and "1 of 2" in page.text

    partial = client.get(f"/jobs/{job_id}/partial/status")
    assert partial.status_code == 200
    assert "Converting deck" in partial.text


def test_retry_diff_clears_unavailable_summary_and_audits(client, tmp_path):
    job_id = _make_job(tmp_path)
    jobs.save_diff(job_id, {
        "active_deck_id": None,
        "counts": {"unavailable": True, "error": "429 rate limit",
                   "prefix_count": 2, "attempts": 3},
        "avg_change_pct": None, "billing_terms_changed": 0,
        "computed_at": "2026-12-15T10:00:00Z"}, [])
    jobs.set_diff_progress(job_id, "unavailable", error="429 rate limit")
    _login(client)

    page = client.get(f"/jobs/{job_id}/review")
    assert "Retry diff" in page.text
    assert f"/jobs/{job_id}/diff/retry" in page.text
    assert client.get(f"/jobs/{job_id}/diff").headers["location"] == (
        f"/jobs/{job_id}/review#review-diff")
    token = _token(page.text)

    assert client.post(f"/jobs/{job_id}/diff/retry").status_code == 403
    response = client.post(f"/jobs/{job_id}/diff/retry",
                           data={"csrf_token": token})
    assert response.status_code == 303
    assert response.headers["location"] == f"/jobs/{job_id}/review?notice=diff_retry"
    assert jobs.get_diff_summary(job_id) is None
    assert jobs.get_diff_progress(job_id) is None
    event = jobs.events_for(job_id)[-1]
    assert event["action"] == "diff_retry" and event["actor"] == "admin"
    assert '"attempts": 3' in event["details_json"]

    jobs.transition(job_id, "approved", action="approved", actor="admin")
    blocked = client.post(f"/jobs/{job_id}/diff/retry",
                          data={"csrf_token": token})
    assert blocked.status_code == 409
    assert "cannot recompute its diff" in blocked.text


def test_ready_job_with_pending_diff_polls_and_shows_progress(client, tmp_path):
    job_id = _make_job(tmp_path)
    jobs.set_diff_progress(job_id, "running", rows=1500,
                           updated_at="2026-12-15T10:00:00Z")
    _login(client)

    job_page = client.get(f"/jobs/{job_id}").text
    assert "Approval is not available yet" in job_page
    assert "Rate comparison is still computing" in job_page
    review = client.get(f"/jobs/{job_id}/review").text
    assert "Rate comparison is still computing" in review
    assert 'name="deck_type"' not in review
    assert client.get(f"/jobs/{job_id}/diff").status_code == 303

    working = client.get(f"/jobs/{job_id}/partial/status")
    assert working.status_code == 200
    assert "Rate Comparison in progress" in working.text
    assert 'hx-trigger="every 5s [canPoll()]"' in working.text

    jobs.save_diff(job_id, {
        "active_deck_id": 203,
        "counts": {"prefix_count": 2, "active_prefix_count": 2, "new": 0,
                   "removed": 0, "increase": 0, "decrease": 0, "unchanged": 2},
        "avg_change_pct": None, "billing_terms_changed": 0,
        "computed_at": "2026-12-15T10:05:00Z"}, [])
    jobs.set_diff_progress(job_id, "computed", rows=2)
    refreshed = client.get(f"/jobs/{job_id}/partial/status?diff_state=running")
    assert refreshed.status_code == 200
    assert "HX-Refresh" not in refreshed.headers
    assert "taskContentChanged" in refreshed.headers.get("HX-Trigger", "")
    assert 'id="job-status-badge" hx-swap-oob="outerHTML"' in refreshed.text
    assert 'id="next-task"' not in refreshed.text
    assert "hx-trigger" not in refreshed.text

    stopped = client.get(f"/jobs/{job_id}/partial/status?diff_state=computed")
    assert stopped.status_code == 200
    assert "hx-trigger" not in stopped.text


def test_ready_job_polling_recovers_when_diff_was_not_yet_started(client, tmp_path):
    job_id = _make_job(tmp_path)
    jobs.clear_diff(job_id)
    _login(client)

    page = client.get(f"/jobs/{job_id}/review").text
    assert "Rate comparison is still computing" in page
    assert "Rate comparison against the current deck is unavailable" not in page
    assert "diff_pending=1" in page

    jobs.save_diff(job_id, {
        "active_deck_id": 203,
        "counts": {"prefix_count": 2, "active_prefix_count": 2, "new": 0,
                   "removed": 0, "increase": 0, "decrease": 0, "unchanged": 2},
        "avg_change_pct": None, "billing_terms_changed": 0,
        "computed_at": "2026-12-15T10:05:00Z"}, [])
    jobs.set_diff_progress(job_id, "computed", rows=2)
    refreshed = client.get(
        f"/jobs/{job_id}/partial/status?page_status=ready_for_review&diff_pending=1")
    assert refreshed.status_code == 200
    assert "taskContentChanged" in refreshed.headers.get("HX-Trigger", "")
    assert "hx-trigger" not in refreshed.text


def test_non_editable_job_hides_understood_and_mapping_forms(client):
    _seed_trunk()
    job_id = jobs.create_job(status="scheduled", trunk_id=87)
    path = pathlib.Path(config.ARCHIVE_DIR) / "orig.csv"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x", encoding="utf-8")
    jobs.add_file(job_id, role="original", path=str(path), sha256="x" * 64,
                  size_bytes=1, original_name="orig.csv")
    jobs.update_job_fields(job_id, column_map_json=json.dumps(
        {"prefix": "ColA", "inter_rate": "ColB", "intra_rate": "ColC"}))
    _login(client)

    page = client.get(f"/jobs/{job_id}/upload").text
    assert "Fields are locked" in page
    assert f'action="/jobs/{job_id}/upload"' not in page
    assert 'class="task-two-col"' not in page
    assert 'class="task-side-col"' not in page
    assert 'id="discard-task"' not in page
    assert "Upload Utility" in page and "read-only" in page
    assert "Back to Activate" in page and f'href="/jobs/{job_id}/activate"' in page
    assert f'href="/jobs/{job_id}/delete">Discard Task</a>' in page

    mapping = client.get(f"/jobs/{job_id}/mapping").text
    assert "Mapping is locked" in mapping
    assert f'action="/jobs/{job_id}/mapping"' not in mapping


def test_understood_save_shows_notice_and_preserves_invalid_values(client, tmp_path):
    job_id = _make_job(tmp_path)
    _login(client)
    token = _token(client.get(f"/jobs/{job_id}/upload").text)

    invalid = client.post(f"/jobs/{job_id}/upload", data={
        "csrf_token": token, "trunk_id": "87", "effective_date": "not-a-date",
        "billing_cycle": "bad", "confirm_billing_cycle": "1"})
    assert invalid.status_code == 400
    assert 'value="bad"' in invalid.text
    assert "billing cycle must look like 12/6" in invalid.text

    saved = client.post(f"/jobs/{job_id}/upload", data={
        "csrf_token": token, "trunk_id": "87", "effective_date": "2027-01-01",
        "billing_cycle": "12/6", "confirm_billing_cycle": "1"})
    assert saved.status_code == 303
    assert saved.headers["location"].endswith("?notice=inputs_unchanged")
    page = client.get(saved.headers["location"]).text
    assert "Saved — inputs are unchanged." in page


def test_page_status_poll_swaps_actions_without_full_refresh(client):
    _seed_trunk()
    job_id = jobs.create_job(status="scheduled", trunk_id=87)
    _login(client)

    same = client.get(f"/jobs/{job_id}/partial/status?page_status=scheduled")
    assert same.status_code == 200
    assert "HX-Refresh" not in same.headers
    assert 'hx-trigger="every 5s [canPoll()]"' in same.text

    jobs.transition(job_id, "active", action="activated", actor="system")
    changed = client.get(f"/jobs/{job_id}/partial/status?page_status=scheduled")
    assert changed.status_code == 200
    assert "HX-Refresh" not in changed.headers
    assert "taskContentChanged" in changed.headers.get("HX-Trigger", "")
    assert 'id="job-status-badge" hx-swap-oob="outerHTML"' in changed.text
    assert 'id="next-task"' not in changed.text
    assert 'id="approve"' not in changed.text
    assert "hx-trigger" not in changed.text

    changed_task = client.get(
        f"/jobs/{job_id}/partial/status?page_status=scheduled&tab=review")
    assert changed_task.status_code == 200
    assert "taskContentChanged" in changed_task.headers.get("HX-Trigger", "")
    changed_understood = client.get(
        f"/jobs/{job_id}/partial/status?page_status=scheduled&tab=understood")
    assert "taskContentChanged" in changed_understood.headers.get("HX-Trigger", "")

    stable = client.get(f"/jobs/{job_id}/partial/status?page_status=active")
    assert stable.status_code == 200
    assert "HX-Refresh" not in stable.headers
    final = client.get(f"/jobs/{job_id}/partial/status")
    assert final.status_code == 200
    assert "hx-trigger" not in final.text


def test_breadcrumb_lists_every_workflow_step_with_always_visible_pages(client, tmp_path):
    job_id = _make_job(tmp_path)
    _login(client)

    html = client.get(f"/jobs/{job_id}/upload").text

    assert 'class="breadcrumb"' in html
    assert 'href="/dashboard"' in html
    assert f"Task #{job_id}" in html
    for label, path in (("Review Deck", "review"), ("Activate", "activate")):
        assert f'href="/jobs/{job_id}/{path}"' in html and f">{label}</a>" in html
    assert ">Upload Files</a>" not in html and ">Publish</a>" not in html
    for path in ("upload", "mapping", "review", "activate"):
        assert client.get(f"/jobs/{job_id}/{path}").status_code == 200
    assert client.get(f"/jobs/{job_id}/publish").status_code == 303
    # The edit utility belongs to Review Deck and is not a separate workflow step.
    assert f'href="/jobs/{job_id}/review" aria-current="page"' in html
    assert 'class="steps"' not in html
    review = client.get(f"/jobs/{job_id}/review").text
    assert 'class="tabs secondary-tabs task-reference-tabs"' in review
    for label in (">Review<", ">Rate Chart<", ">Preview<", ">Files<", ">History<"):
        assert label in review
    assert ">Full diff<" not in review
    assert ">Mapping<" not in review  # normal known-layout tasks hide the mapping editor
    css_dir = config.ROOT / "webapp/static/css"
    css = "\n".join(path.read_text(encoding="utf-8") for path in sorted(css_dir.glob("*.css")))
    assert ".breadcrumb ol" in css and "flex-direction: row" in css
    assert "flex-wrap: nowrap" in css and "white-space: nowrap" in css
    assert "/static/css/base.css?v=" in html and "/static/app.js?v=" in html


def test_ready_job_page_order_collapses_edit_form_and_puts_facts_last(client, tmp_path):
    job_id = _make_job(tmp_path)
    _login(client)

    html = client.get(f"/jobs/{job_id}/upload").text

    assert 'id="deck-inputs"' in html
    assert 'id="source-files"' in html
    assert 'id="approve"' not in html
    assert 'id="next-task"' not in html
    assert 'id="job-facts"' not in html
    assert 'class="tabs secondary-tabs"' not in html
    assert '<details class="edit-details"' in html
    assert "<summary>Edit</summary>" in html
    assert "Save inputs" in html
    assert "never approves" in html
    assert html.count('action="/jobs/' + str(job_id) + '/upload"') == 1
    review = client.get(f"/jobs/{job_id}/review").text
    assert 'action="/jobs/' + str(job_id) + '/upload"' not in review
    assert f'href="/jobs/{job_id}/upload"' in review
    assert "Rate Deck Information" in review
    assert "Confirmed in Upload Files" not in review


def test_status_change_removes_stale_approve_panel_with_oob_swap(client, tmp_path):
    job_id = _make_job(tmp_path)
    _login(client)
    jobs.transition(job_id, "approved", action="approved", actor="admin")

    response = client.get(
        f"/jobs/{job_id}/partial/status?page_status=ready_for_review")

    assert response.status_code == 200
    assert "HX-Refresh" not in response.headers
    assert "taskContentChanged" in response.headers.get("HX-Trigger", "")
    assert 'id="next-task"' not in response.text
    assert 'id="job-status-badge" hx-swap-oob="outerHTML"' in response.text
    assert 'id="approve"' not in response.text
    assert 'hx-trigger="every 5s [canPoll()]"' in response.text


def test_understood_rejects_invalid_values(client, tmp_path):
    job_id = _make_job(tmp_path)
    _login(client)
    token = _token(client.get(f"/jobs/{job_id}/upload").text)

    bad_date = client.post(f"/jobs/{job_id}/upload", data={
        "csrf_token": token, "trunk_id": "87", "effective_date": "whenever",
        "billing_cycle": "12/6"})
    assert bad_date.status_code == 400
    assert "valid date" in bad_date.text

    bad_cycle = client.post(f"/jobs/{job_id}/upload", data={
        "csrf_token": token, "trunk_id": "87", "effective_date": "2027-02-02",
        "billing_cycle": "nonsense"})
    assert bad_cycle.status_code == 400
    assert "12/6" in bad_cycle.text

    bad_trunk = client.post(f"/jobs/{job_id}/upload", data={
        "csrf_token": token, "trunk_id": "999", "effective_date": "2027-02-02",
        "billing_cycle": "12/6"})
    assert bad_trunk.status_code == 400
    assert "Choose a trunk" in bad_trunk.text
    assert jobs.get_job(job_id)["status"] == "ready_for_review"


def test_understood_edit_blocked_after_approval(client):
    _seed_trunk()
    job_id = jobs.create_job(status="uploaded", trunk_id=87)
    _login(client)
    token = _token(client.get("/queue").text)

    response = client.post(f"/jobs/{job_id}/upload", data={
        "csrf_token": token, "trunk_id": "87", "effective_date": "2027-02-02",
        "billing_cycle": "12/6"})

    assert response.status_code == 409
    assert "can no longer be edited" in response.text


def test_understood_requires_csrf(client, tmp_path):
    job_id = _make_job(tmp_path)
    _login(client)

    response = client.post(f"/jobs/{job_id}/upload", data={"trunk_id": "87"})

    assert response.status_code == 403


# --- status panel -----------------------------------------------------------

def test_status_partial_polls_while_working_and_stops_when_waiting(client):
    _seed_trunk()
    received = jobs.create_job(status="received", trunk_id=87)
    waiting = jobs.create_job(status="ready_for_review", trunk_id=87)
    _login(client)

    working = client.get(f"/jobs/{received}/partial/status")
    assert working.status_code == 200
    assert 'id="job-status"' in working.text
    assert 'hx-trigger="every 5s [canPoll()]"' in working.text
    assert f"/jobs/{received}/partial/status" in working.text

    stopped = client.get(f"/jobs/{waiting}/partial/status")
    assert stopped.status_code == 200
    assert "</section>" in stopped.text
    assert "hx-trigger" not in stopped.text


@pytest.mark.parametrize("status", ["needs_input", "uploaded", "active", "rolled_back"])
def test_terminal_or_waiting_statuses_stop_polling(client, status):
    _seed_trunk()
    job_id = jobs.create_job(status=status, trunk_id=87)
    _login(client)

    partial = client.get(f"/jobs/{job_id}/partial/status")
    assert partial.status_code == 200
    assert "hx-trigger" not in partial.text
    assert "hx-get" not in partial.text


def test_failed_status_shows_reason_and_retry_moves_to_received(client):
    _seed_trunk()
    job_id = jobs.create_job(status="received", trunk_id=87)
    jobs.transition(job_id, "failed", action="process", failure_reason="boom")
    _login(client)

    partial = client.get(f"/jobs/{job_id}/partial/status")
    assert partial.status_code == 200
    assert "boom" in partial.text
    assert f"/jobs/{job_id}/retry" not in partial.text

    page = client.get(f"/jobs/{job_id}/upload").text
    assert f"/jobs/{job_id}/retry" in page
    token = _token(page)
    retried = client.post(f"/jobs/{job_id}/retry", data={"csrf_token": token})
    assert retried.status_code == 303
    assert jobs.get_job(job_id)["status"] == "received"
    assert jobs.events_for(job_id)[-1]["action"] == "retry"


def test_retry_rejects_a_ready_job(client):
    _seed_trunk()
    job_id = jobs.create_job(status="ready_for_review", trunk_id=87)
    _login(client)
    token = _token(client.get("/queue").text)

    assert client.post(f"/jobs/{job_id}/retry", data={"csrf_token": token}).status_code == 409


# --- Preview tab ------------------------------------------------------------

def test_preview_shows_summary_findings_and_rows(client, tmp_path):
    job_id = _make_job(tmp_path, DUP_CSV, "dup.csv")
    _login(client)

    page = client.get(f"/jobs/{job_id}/preview")

    assert page.status_code == 200
    assert "Conversion preview" in page.text
    assert "duplicate_prefix" in page.text
    assert "2 Rows Affected" in page.text
    assert "Affected Rows" not in page.text
    assert "Show All" not in page.text
    assert "Jump to row 1" in page.text
    assert "View in Review" in page.text
    assert f'href="/jobs/{job_id}/review#finding-' in page.text
    assert "First affected rows:" in page.text
    assert f"/jobs/{job_id}/preview?file_id=" in page.text and "row=0" in page.text
    assert "Rows per page" in page.text and "30 rows" in page.text
    assert "Showing rows 1&ndash;" in page.text
    assert '<td class="mono preview-row-number">1</td>' in page.text
    assert '<td class="mono preview-row-number">2</td>' in page.text
    assert "1201200" in page.text
    assert "0.001" in page.text
    converted = _converted_file(job_id)
    assert "Download CSV" in page.text
    assert f'href="/jobs/{job_id}/files/{converted["id"]}"' in page.text


def test_preview_empty_filter_message_offers_clear_filters(client, tmp_path):
    job_id = _make_job(tmp_path)
    _login(client)

    page = client.get(f"/jobs/{job_id}/preview?q=9999999&npa=999&nxx=999")

    assert page.status_code == 200
    html = page.text
    assert "No rows match these filters" in html
    assert "This converted file contains headers but no data rows" not in html
    assert "0 rows matching filters" in html
    assert "Clear Filters" in html
    assert "clear filters</a>" in html


def test_preview_finding_link_preserves_page_size_and_numbers_rows(client, tmp_path):
    job_id = _make_job(tmp_path, DUP_CSV, "dup.csv")
    _login(client)

    page = client.get(f"/jobs/{job_id}/preview?file_id="
                      f"{_converted_file(job_id)['id']}&page_size=50")

    assert page.status_code == 200
    html = page.text
    assert "row=0&amp;page_size=50#preview-row-0" in html
    assert "page_size=50" in html and "50 rows" in html
    assert '<option value="50" selected' in html


def test_preview_formats_large_row_counts(client, tmp_path):
    job_id = _make_job(tmp_path, DUP_CSV, "dup.csv")
    jobs.update_job_fields(job_id, converted_row_count=234258)
    _login(client)

    page = client.get(f"/jobs/{job_id}/preview")

    assert "234,258" in page.text
    assert ">234258<" not in page.text


def test_preview_preserves_decimal_text(client, tmp_path):
    job_id = _make_job(tmp_path)
    _login(client)

    page = client.get(f"/jobs/{job_id}/preview")

    assert "0.0070" in page.text


def test_preview_paginates_30_by_default(client, tmp_path):
    lines = ["Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur,Effective Date"]
    for i in range(150):
        lines.append(f"1{2000 + i:06d},0.001,0.001,12,6,2027-01-01")
    job_id = _make_job(tmp_path, "\n".join(lines) + "\n", "many.csv")
    _login(client)

    first = client.get(f"/jobs/{job_id}/preview")
    second = client.get(f"/jobs/{job_id}/preview?page=2")

    assert "Page 1 of 5" in first.text
    assert "Showing rows 1&ndash;30 of 150" in first.text
    assert "1002000" in first.text and "1002030" not in first.text
    assert "Page 2 of 5" in second.text
    assert "Showing rows 31&ndash;60 of 150" in second.text
    assert "1002030" in second.text
    assert "page_size=30" in first.text
    assert '<option value="30" selected' in first.text
    assert "page=5#preview-rows" in first.text
    assert "page=2#preview-rows" in first.text
    assert "&larr;" not in first.text
    assert 'id="preview-page-input"' in first.text
    assert 'max="5"' in first.text


def test_preview_page_size_selector_caps_at_100(client, tmp_path):
    lines = ["Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur,Effective Date"]
    for i in range(150):
        lines.append(f"1{2000 + i:06d},0.001,0.001,12,6,2027-01-01")
    job_id = _make_job(tmp_path, "\n".join(lines) + "\n", "many.csv")
    _login(client)

    fifty = client.get(f"/jobs/{job_id}/preview?page_size=50")
    hundred = client.get(f"/jobs/{job_id}/preview?page_size=100")
    capped = client.get(f"/jobs/{job_id}/preview?page_size=500")
    invalid = client.get(f"/jobs/{job_id}/preview?page_size=abc")

    assert "Page 1 of 3" in fifty.text
    assert "Showing rows 1&ndash;50 of 150" in fifty.text
    assert "page_size=50" in fifty.text
    assert "Page 1 of 2" in hundred.text
    assert "Showing rows 1&ndash;100 of 150" in hundred.text
    assert "1002099" in hundred.text and "1002100" not in hundred.text
    assert "Showing rows 1&ndash;100 of 150" in capped.text
    assert "Page 1 of 5" in invalid.text
    assert "Showing rows 1&ndash;30 of 150" in invalid.text


def test_preview_row_jump_opens_page_and_highlights_row(client, tmp_path):
    lines = ["Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur,Effective Date"]
    for i in range(150):
        lines.append(f"1{2000 + i:06d},0.001,0.001,12,6,2027-01-01")
    job_id = _make_job(tmp_path, "\n".join(lines) + "\n", "many.csv")
    _login(client)

    page = client.get(f"/jobs/{job_id}/preview?row=35&page_size=50")

    assert page.status_code == 200
    assert "Page 1 of 3" in page.text
    assert 'id="preview-row-35" class="preview-target-row" aria-current="true"' in page.text
    assert '<td class="mono preview-row-number">36</td>' in page.text
    assert "Highlighted row 36 of 150" in page.text
    assert "1002035" in page.text


def test_preview_file_selector_for_multiple_converted_files(client, tmp_path):
    _seed_trunk()
    job_id = jobs.create_job(trunk_id=87)
    other = ("Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur,Effective Date\n"
             "1201300,0.001,0.001,12,6,2027-01-01\n")
    for name, text in (("a.csv", GOOD_CSV), ("b.csv", other)):
        path = tmp_path / name
        path.write_text(text, encoding="utf-8")
        jobs.add_file(job_id, role="original", path=str(path), sha256="x" * 64,
                      size_bytes=len(text), original_name=name)
    job_runner.process_job(job_id)
    converted = [f for f in jobs.list_files(job_id) if f["role"] == "converted"]
    assert len(converted) == 2
    second_id = converted[1]["id"]
    _login(client)

    page = client.get(f"/jobs/{job_id}/preview")

    assert 'name="file_id"' in page.text and "a.csv.converted.csv" in page.text
    assert "b.csv.converted.csv" in page.text

    scoped = client.get(f"/jobs/{job_id}/preview?file_id={second_id}")
    assert "1201300" in scoped.text


def test_preview_filters_by_npa_nxx_and_full_prefix(client, tmp_path):
    csv_text = (
        "Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur,Effective Date\n"
        "1201200,0.001,0.001,12,6,2027-01-01\n"
        "1201299,0.002,0.002,12,6,2027-01-01\n"
        "1301200,0.003,0.003,12,6,2027-01-01\n"
    )
    job_id = _make_job(tmp_path, csv_text, "split.csv")
    _login(client)

    page = client.get(f"/jobs/{job_id}/preview").text
    assert "Country Code" in page and ">NPA<" in page and ">NXX<" in page
    assert 'class="prefix-cc"' in page and 'class="prefix-npa"' in page
    assert 'class="prefix-nxx"' in page
    assert ">201<" in page and ">299<" in page

    by_npa = client.get(f"/jobs/{job_id}/preview?npa=201").text
    assert 'title="1201200"' in by_npa and 'title="1301200"' not in by_npa
    by_nxx = client.get(f"/jobs/{job_id}/preview?nxx=299").text
    assert 'title="1201299"' in by_nxx and 'title="1201200"' not in by_nxx
    by_full = client.get(f"/jobs/{job_id}/preview?q=1301200").text
    assert 'title="1301200"' in by_full and 'title="1201200"' not in by_full


def test_preview_before_conversion_says_so(client, tmp_path):
    job_id = _make_job(tmp_path, process=False)
    _login(client)

    page = client.get(f"/jobs/{job_id}/preview")

    assert "Not converted yet" in page.text


# --- Files + downloads ------------------------------------------------------

def test_files_tab_and_authenticated_downloads(client, tmp_path):
    job_id = _make_job(tmp_path)
    _login(client)
    files = jobs.list_files(job_id)
    original = next(f for f in files if f["role"] == "original")
    converted = next(f for f in files if f["role"] == "converted")

    listing = client.get(f"/jobs/{job_id}/files")
    assert listing.status_code == 200
    assert "deck.csv" in listing.text
    assert f"/jobs/{job_id}/files/{converted['id']}" in listing.text

    download = client.get(f"/jobs/{job_id}/files/{converted['id']}")
    assert download.status_code == 200
    assert "attachment" in download.headers["content-disposition"]
    assert "prefix,destination,inter_rate" in download.text
    assert "0.0070" in download.text

    original_download = client.get(f"/jobs/{job_id}/files/{original['id']}")
    assert original_download.status_code == 200
    assert "Effective Date" in original_download.text


def test_download_rejects_mismatched_job_or_missing_file(client, tmp_path):
    first = _make_job(tmp_path)
    second = _make_job(tmp_path)
    _login(client)
    first_file = jobs.list_files(first)[0]["id"]

    assert client.get(f"/jobs/{second}/files/{first_file}").status_code == 404
    assert client.get(f"/jobs/{first}/files/9999").status_code == 404


def test_downloads_neutralise_formula_cells(client, tmp_path):
    evil = ("Prefix,Destination,Inter Rate,Intra Rate,Min Dur,Inc Dur,Effective Date\n"
            "1201200,=cmd|calc,0.001,0.001,12,6,2027-01-01\n")
    job_id = _make_job(tmp_path, evil, "formula.csv")
    _login(client)
    original = next(f for f in jobs.list_files(job_id) if f["role"] == "original")

    download = client.get(f"/jobs/{job_id}/files/{original['id']}")

    assert download.status_code == 200
    assert "'=cmd|calc" in download.text
    assert ",=cmd|calc" not in download.text


# --- History + escaping + smoke --------------------------------------------

def test_history_tab_lists_events(client, tmp_path):
    job_id = _make_job(tmp_path)
    _login(client)

    page = client.get(f"/jobs/{job_id}/history")

    assert page.status_code == 200
    assert "created" in page.text and "processed" in page.text


def test_carrier_and_file_text_is_escaped_in_pages(client, tmp_path):
    evil = ("Prefix,Destination,Inter Rate,Intra Rate,Min Dur,Inc Dur,Effective Date\n"
            "1201200,=cmd|calc,0.001,0.001,12,6,2027-01-01\n")
    job_id = _make_job(tmp_path, evil, "evil.csv", portal=_EvilPortal)
    _login(client)

    for path in ("/queue", "/trunks", f"/jobs/{job_id}/upload",
                 f"/jobs/{job_id}/preview"):
        html = client.get(path).text
        assert "<script>alert(1)</script>" not in html
        assert "<img src=x onerror" not in html
        assert "&lt;script&gt;" in html or "&lt;img" in html


def test_all_tabs_render_without_inline_scripts(client, tmp_path):
    job_id = _make_job(tmp_path)
    _login(client)
    for suffix in ("", "/upload", "/preview", "/files", "/history"):
        response = client.get(f"/jobs/{job_id}{suffix}")
        assert response.status_code == 200, suffix
        assert not re.search(r"<script(?![^>]*\bsrc=)", response.text)
        assert not re.search(r"\sstyle=", response.text)
