"""D4 approve/reject panel, approval rules, state guards, status polling states."""
import pathlib
import re
import sys

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import config
import diff_runner
import directory
import job_runner
import jobs
import assignments
from webapp import security
from webapp.app import create_app

PASSWORD_HASH = security.hash_password("s3cret")
TOKEN_RE = re.compile(r'name="csrf_token" value="([^"]+)"')

GOOD_CSV = (
    "Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur,Effective Date\n"
    "1201200,0.001,0.001,12,6,2027-01-01\n"
    "1201201,0.002,0.002,12,6,2027-01-01\n"
)
WARN_CSV = (
    "Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur,Effective Date\n"
    "555,0.001,0.001,12,6,2027-01-01\n"
)
ERR_CSV = (
    "Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur,Effective Date\n"
    "1201200,0.001,0.001,12,6,2027-01-01\n"
    "1201200,0.002,0.002,12,6,2027-01-01\n"
)
NODATE_CSV = (
    "Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur\n"
    "1201200,0.001,0.001,12,6\n"
)


class _DirPortal:
    def list_carriers(self):
        return [{"id": 59, "name": "BTCL Test Carrier"}]

    def list_trunks(self):
        return [{"id": 87, "carrier_id": 59, "name": "BTCL TNT TRUNK",
                 "rate_deck_id": 203}]


class _EmptyActive:
    def get_trunk_active_deck_id(self, trunk_id):
        return None

    def get_deck_rows(self, deck_id):
        return []


class _ErrorActive:
    def get_trunk_active_deck_id(self, trunk_id):
        raise RuntimeError("portal down")

    def get_deck_rows(self, deck_id):
        raise RuntimeError("portal down")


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


def _make_job(tmp_path, csv_text=GOOD_CSV, *, confirmed=1, diff_error=False,
              compute_diff=True):
    directory.sync_trunks(_DirPortal(), now="2026-12-15T10:00:00Z")
    job_id = jobs.create_job(trunk_id=87)
    path = tmp_path / "deck.csv"
    path.write_text(csv_text, encoding="utf-8")
    jobs.add_file(job_id, role="original", path=str(path), sha256="x" * 64,
                  size_bytes=len(csv_text), original_name="deck.csv")
    job_runner.process_job(job_id)
    jobs.update_job_fields(job_id, billing_cycle_confirmed=confirmed)
    if compute_diff:
        portal = _ErrorActive() if diff_error else _EmptyActive()
        diff_runner.compute_diff(portal, job_id, now="2026-12-15T12:00:00Z")
    return job_id


def _approve(client, job_id, *, extra=None):
    page = client.get(f"/jobs/{job_id}/review")
    data = {"csrf_token": _token(page.text)}
    if extra:
        data.update(extra)
    return client.post(f"/jobs/{job_id}/approve", data=data)


def _warning_ids(job_id):
    return [f["id"] for f in jobs.list_findings(job_id) if f["severity"] == "warn"]


# --- approve panel ----------------------------------------------------------

def test_approve_panel_renders_on_review_page(client, tmp_path):
    job_id = _make_job(tmp_path)
    _login(client)

    html = client.get(f"/jobs/{job_id}/review").text

    assert "Approve deck" in html
    assert "Review &amp; approve" not in html
    assert 'name="deck_type"' not in html
    assert "Full replacement" not in html
    assert "Delta (partial changes)" not in html
    assert "Create deck" in html and "BTCL TNT 01/01/2027" in html
    assert "BTCL TNT TRUNK" in html
    assert "Billing cycle" in html and "LRN billing ON" in html
    assert "with 2 rows." in html
    assert "Confirm 12/6 billing" not in html
    assert "Approve &amp; Start Publishing" in html
    assert "Approval publishes and verifies" not in html
    assert "Approving queues deck creation, upload and verification" in html
    assert 'name="activation"' not in html
    assert 'name="activate_date"' not in html
    assert "Activate immediately" not in html
    assert "Reject" in html
    assert 'class="review-layout"' in html
    assert 'class="review-layout has-side"' not in html
    assert 'class="review-side"' not in html
    assert html.index('id="review-diff"') < html.index('id="approve"')

    shell = client.get(f"/jobs/{job_id}").text
    assert 'name="deck_type"' not in shell
    assert f'href="/jobs/{job_id}/review" aria-current="page"' in shell


def test_approve_warning_card_is_friendly_and_links_to_finding(client, tmp_path):
    job_id = _make_job(tmp_path, WARN_CSV)
    finding = next(f for f in jobs.list_findings(job_id)
                   if f["severity"] == "warn")
    _login(client)

    html = client.get(f"/jobs/{job_id}/review").text

    assert f'id="ack-{finding["id"]}"' in html
    assert re.search(rf'name="ack_{finding["id"]}"[^>]*required', html)
    assert "Warnings to acknowledge" in html
    assert "Prefix length" in html
    assert "1 Row Affected" in html
    assert f'href="/jobs/{job_id}/review#finding-{finding["id"]}"' in html
    assert "View finding" in html
    assert "warn prefix_length:" not in html


def test_review_single_file_omits_separate_converted_files_phrase(client, tmp_path):
    job_id = _make_job(tmp_path)
    _login(client)

    html = client.get(f"/jobs/{job_id}/review").text

    assert "1 file" in html
    assert "separate converted files" not in html


def test_approve_summary_formats_large_row_counts(client, tmp_path):
    job_id = _make_job(tmp_path)
    jobs.update_job_fields(job_id, converted_row_count=29544)
    _login(client)

    html = client.get(f"/jobs/{job_id}/review").text

    assert "29,544 rows." in html
    assert "LRN billing ON" in html
    assert "29544 rows" not in html


def test_approve_panel_hidden_when_not_ready(client):
    directory.sync_trunks(_DirPortal(), now="2026-12-15T10:00:00Z")
    job_id = jobs.create_job(status="approved", trunk_id=87)
    _login(client)

    html = client.get(f"/jobs/{job_id}/review").text
    # Completed tasks keep a read-only Review Deck view, without the approval form.
    assert "Rate Deck Information" in html and "review-unavailable" not in html
    for expected in ("Carrier Name", "Trunk Name", "Effective date", "Billing Cycle",
                     "Source files", "Planned Deck Name"):
        assert expected in html
    assert "BTCL Test Carrier" in html and "BTCL TNT TRUNK" in html
    assert "Confirmed in Upload Files" not in html
    assert ">Edit<" in html
    assert "Progress Status" in html and "Task status" not in html
    assert 'class="review-layout"' in html
    assert 'class="review-layout has-side"' not in html
    assert 'name="deck_type"' not in html
    assert 'id="approve"' not in html

    shell = client.get(f"/jobs/{job_id}").text
    assert 'name="deck_type"' not in shell


def test_approve_blockers_are_shown_without_form(client, tmp_path):
    job_id = _make_job(tmp_path, ERR_CSV)
    _login(client)

    html = client.get(f"/jobs/{job_id}/review").text

    assert "Approval is not available" in html
    assert "Fix the validation errors" in html
    assert 'name="deck_type"' not in html
    assert 'name="ack_' not in html
    assert 'id="approve"' not in html
    assert f"/jobs/{job_id}/preview" in html


# --- approve happy path -----------------------------------------------------

def test_approve_full_saves_fields_and_audit(client, tmp_path):
    job_id = _make_job(tmp_path)
    _login(client)

    response = _approve(client, job_id)

    assert response.status_code == 303
    job = jobs.get_job(job_id)
    assert job["status"] == "approved"
    assert job["deck_type"] == "full"
    assert job["requested_deck_name"] == "BTCL TNT 01/01/2027"
    assert job["approved_by"] == "admin"
    assert job["approved_at"]
    event = jobs.events_for(job_id)[-1]
    assert event["action"] == "approved" and event["actor"] == "admin"
    assert '"deck_type": "full"' in event["details_json"]


def test_approve_with_immediate_activation_sets_flag_and_notice(client, tmp_path):
    job_id = _make_job(tmp_path)
    _login(client)

    response = _approve(client, job_id, extra={"activation": "immediate"})

    assert response.status_code == 303
    assert response.headers["location"] == f"/jobs/{job_id}?notice=approved_immediate"
    job = jobs.get_job(job_id)
    assert job["status"] == "approved" and job["activate_now"] == 1
    event = jobs.events_for(job_id)[-1]
    assert event["action"] == "approved"
    assert '"activation": "immediate"' in event["details_json"]
    page = client.get(f"/jobs/{job_id}?notice=approved_immediate").text
    assert "activate the deck immediately" in page


def test_approve_immediate_blocked_when_another_activation_is_pending(client, tmp_path):
    job_id = _make_job(tmp_path)
    assignments.schedule(deck_id=999, deck_name="Other", trunk_id=87,
                         trunk_name="BTCL TNT TRUNK", run_at="2026-12-16T00:00:00Z")
    _login(client)

    response = _approve(client, job_id, extra={"activation": "immediate"})

    assert response.status_code == 400
    assert "Cannot activate immediately" in response.text
    job = jobs.get_job(job_id)
    assert job["status"] == "ready_for_review" and not job["activate_now"]


def test_approve_records_full_replacement_and_ignores_legacy_delta(client, tmp_path):
    job_id = _make_job(tmp_path)
    _login(client)

    response = _approve(client, job_id, extra={"deck_type": "delta"})

    assert response.status_code == 303
    job = jobs.get_job(job_id)
    assert job["status"] == "approved"
    assert job["deck_type"] == "full"


def test_approve_blocked_by_validation_errors(client, tmp_path):
    job_id = _make_job(tmp_path, ERR_CSV)
    _login(client)

    response = _approve(client, job_id)

    assert response.status_code == 400
    assert "validation errors" in response.text
    assert jobs.get_job(job_id)["status"] == "ready_for_review"


def test_approve_requires_every_warning_acknowledged(client, tmp_path):
    job_id = _make_job(tmp_path, WARN_CSV)
    warning_ids = _warning_ids(job_id)
    assert warning_ids
    _login(client)

    blocked = _approve(client, job_id)
    assert blocked.status_code == 400
    assert "Acknowledge all" in blocked.text
    assert jobs.get_job(job_id)["status"] == "ready_for_review"

    acked = _approve(client, job_id,
                     extra={f"ack_{warning_ids[0]}": "1"})
    assert acked.status_code == 303
    assert jobs.get_job(job_id)["status"] == "approved"
    finding = next(f for f in jobs.list_findings(job_id) if f["id"] == warning_ids[0])
    assert finding["acknowledged_by"] == "admin" and finding["acknowledged_at"]


def test_approve_error_keeps_approval_form_available(client, tmp_path):
    job_id = _make_job(tmp_path, WARN_CSV, confirmed=1)
    warning_ids = _warning_ids(job_id)
    assert warning_ids
    _login(client)

    response = _approve(client, job_id)

    assert response.status_code == 400
    assert "Acknowledge all" in response.text
    assert "Approve deck" in response.text
    assert f'name="ack_{warning_ids[0]}"' in response.text
    assert 'name="deck_type"' not in response.text

    assert "Approve deck" in client.get(
        f"/jobs/{job_id}/review").text


def test_blocked_review_hides_approve_controls(client, tmp_path):
    job_id = _make_job(tmp_path, confirmed=0)
    _login(client)

    html = client.get(f"/jobs/{job_id}/review").text

    assert "Approval is not available" in html
    assert "Confirm the billing cycle" in html
    assert 'name="deck_type"' not in html
    assert 'name="ack_' not in html
    assert 'id="approve"' not in html


def test_review_shows_affected_rows_table_instead_of_raw_json(client, tmp_path):
    job_id = _make_job(tmp_path)
    jobs.replace_findings(job_id, [{
        "file_id": None, "severity": "warn", "code": "prefix_length",
        "message": "2 prefixes do not match standard NPA/NXX",
        "rows": [0, 1],
    }])
    _login(client)

    html = client.get(f"/jobs/{job_id}/review").text

    assert "2 Rows Affected" in html
    assert "Affected Rows" in html and "Country Code" in html
    assert ">NPA<" in html and ">NXX<" in html
    assert "1" in html and "201" in html and "200" in html
    assert "[0, 1]" not in html


def test_review_shows_first_30_affected_rows_then_expands_all(client, tmp_path):
    lines = ["Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur,Effective Date"]
    for index in range(40):
        lines.append(f"12012{index:02d},0.001,0.001,12,6,2027-01-01")
    job_id = _make_job(tmp_path, "\n".join(lines) + "\n")
    jobs.replace_findings(job_id, [{
        "file_id": None, "severity": "warn", "code": "prefix_length",
        "message": "40 prefixes need review", "rows": list(range(40)),
    }])
    _login(client)

    html = client.get(f"/jobs/{job_id}/review").text

    assert "40 Rows Affected" in html
    assert "Affected Rows" in html and "first 30 of 40" in html
    assert "Show All 40 Affected Rows" in html
    assert html.count('class="mono preview-row-number"') == 70


def test_approve_requires_billing_cycle_confirmation(client, tmp_path):
    job_id = _make_job(tmp_path, confirmed=0)
    _login(client)

    blocked = _approve(client, job_id)
    assert blocked.status_code == 400
    assert "Confirm the billing cycle" in blocked.text
    assert jobs.get_job(job_id)["status"] == "ready_for_review"

    jobs.update_job_fields(job_id, billing_cycle_confirmed=1)
    assert _approve(client, job_id).status_code == 303


def test_approve_blocked_when_diff_is_unavailable(client, tmp_path):
    job_id = _make_job(tmp_path, diff_error=True)
    _login(client)

    review = client.get(f"/jobs/{job_id}/review").text
    assert "Rate comparison against the current deck is unavailable" in review
    assert 'name="deck_type"' not in review
    response = _approve(client, job_id)
    assert response.status_code == 400
    assert "unavailable" in response.text
    assert jobs.get_job(job_id)["status"] == "ready_for_review"


def test_approve_blocked_when_diff_has_not_been_computed(client, tmp_path):
    job_id = _make_job(tmp_path, compute_diff=False)
    _login(client)

    response = _approve(client, job_id)

    assert response.status_code == 400
    assert "Rate comparison is still computing" in response.text
    assert "Open Rate Comparison" not in response.text


def test_approve_requires_delta_warning_acknowledgement(client, tmp_path):
    job_id = _make_job(tmp_path)
    jobs.save_diff(job_id, {
        "active_deck_id": 7,
        "counts": {"new": 2, "removed": 0, "increase": 0, "decrease": 0, "unchanged": 0,
                   "prefix_count": 2, "active_prefix_count": 10},
        "avg_change_pct": None, "billing_terms_changed": 0,
        "computed_at": "2026-12-15T12:00:00Z"}, [
        {"prefix": "1201200", "change": "new", "new_inter": "0.001"}])
    _login(client)

    page = client.get(f"/jobs/{job_id}/review")
    assert re.search(r'name="ack_delta_full"[^>]*required', page.text)
    assert "Low coverage" in page.text
    assert "Prefixes not in this deck will not be included in the new deck." in page.text
    assert "approve as a full replacement anyway" not in page.text
    low = client.get(f"/jobs/{job_id}/review").text
    assert "Low deck coverage" in low
    assert "Choose Delta to retain unmatched rates" not in low
    blocked = _approve(client, job_id)
    assert blocked.status_code == 400
    assert "Acknowledge the low-coverage warning before approving." in blocked.text
    assert jobs.get_job(job_id)["status"] == "ready_for_review"

    acked = _approve(client, job_id, extra={"ack_delta_full": "1"})
    assert acked.status_code == 303
    assert jobs.get_job(job_id)["status"] == "approved"


def test_approve_blocked_without_an_effective_date(client, tmp_path):
    job_id = _make_job(tmp_path, NODATE_CSV)
    warning_ids = _warning_ids(job_id)
    _login(client)

    response = _approve(client, job_id,
                        extra={f"ack_{wid}": "1" for wid in warning_ids})

    assert response.status_code == 400
    assert "effective date" in response.text
    assert jobs.get_job(job_id)["status"] == "ready_for_review"


# --- reject -----------------------------------------------------------------

def test_reject_requires_a_reason(client, tmp_path):
    job_id = _make_job(tmp_path)
    _login(client)
    token = _token(client.get(f"/jobs/{job_id}").text)

    response = client.post(f"/jobs/{job_id}/reject",
                           data={"csrf_token": token, "reason": "  "})

    assert response.status_code == 400
    assert "reason is required" in response.text
    assert jobs.get_job(job_id)["status"] == "ready_for_review"


def test_reject_marks_the_job_failed_with_the_reason(client, tmp_path):
    job_id = _make_job(tmp_path)
    _login(client)
    token = _token(client.get(f"/jobs/{job_id}").text)

    response = client.post(f"/jobs/{job_id}/reject",
                           data={"csrf_token": token, "reason": "wrong rates"})

    assert response.status_code == 303
    job = jobs.get_job(job_id)
    assert job["status"] == "failed"
    assert job["failure_reason"] == "Rejected: wrong rates"
    event = jobs.events_for(job_id)[-1]
    assert event["action"] == "rejected" and event["actor"] == "admin"


# --- state guards + CSRF ----------------------------------------------------

def test_approve_and_reject_reject_invalid_statuses(client, tmp_path):
    job_id = _make_job(tmp_path)
    _login(client)
    assert _approve(client, job_id).status_code == 303

    again = _approve(client, job_id)
    assert again.status_code == 409
    assert "cannot be approved" in again.text

    token = _token(client.get("/queue").text)
    rejected = client.post(f"/jobs/{job_id}/reject",
                           data={"csrf_token": token, "reason": "x"})
    assert rejected.status_code == 409
    assert "cannot be rejected" in rejected.text


def test_approve_rejects_a_needs_input_job(client):
    directory.sync_trunks(_DirPortal(), now="2026-12-15T10:00:00Z")
    job_id = jobs.create_job(status="needs_input", trunk_id=87)
    _login(client)
    token = _token(client.get(f"/jobs/{job_id}").text)

    response = client.post(f"/jobs/{job_id}/approve",
                           data={"csrf_token": token, "deck_type": "full"})

    assert response.status_code == 409


def test_approve_and_reject_require_csrf(client, tmp_path):
    job_id = _make_job(tmp_path)
    _login(client)

    assert client.post(f"/jobs/{job_id}/approve",
                       data={"deck_type": "full"}).status_code == 403
    assert client.post(f"/jobs/{job_id}/reject",
                       data={"reason": "x"}).status_code == 403


# --- polling states ---------------------------------------------------------

def test_status_partial_polls_approved_and_stops_when_uploaded(client):
    directory.sync_trunks(_DirPortal(), now="2026-12-15T10:00:00Z")
    approved = jobs.create_job(status="approved", trunk_id=87)
    uploaded = jobs.create_job(status="uploaded", trunk_id=87)
    _login(client)

    approved_partial = client.get(f"/jobs/{approved}/partial/status")
    assert approved_partial.status_code == 200
    assert 'hx-trigger="every 5s [canPoll()]"' in approved_partial.text
    uploaded_partial = client.get(f"/jobs/{uploaded}/partial/status")
    assert uploaded_partial.status_code == 200
    assert "hx-trigger" not in uploaded_partial.text


def test_review_page_embeds_findings_and_compact_rate_diff(client, tmp_path):
    job_id = _make_job(tmp_path)
    jobs.save_diff(job_id, {
        "active_deck_id": 203,
        "counts": {"new": 1, "removed": 0, "increase": 0, "decrease": 0,
                   "unchanged": 1, "prefix_count": 2, "active_prefix_count": 2},
        "avg_change_pct": None, "billing_terms_changed": 0,
        "computed_at": "2026-12-15T12:00:00Z"}, [
        {"prefix": "1201200", "change": "new", "new_inter": "0.001"}])
    _login(client)

    html = client.get(f"/jobs/{job_id}/review").text

    assert "Validation Findings" in html
    assert "Rate Comparison" in html
    assert "120" in html and "200" in html  # prefix split into CC/NPA/NXX
    assert "Current Inter Rate" in html and "New Inter Rate" in html and "% Change" in html
    assert "Approve deck" in html and "Approve &amp; Start Publishing" in html
    assert 'class="review-layout"' in html
    assert 'class="review-layout has-side"' not in html
    assert html.index('id="review-diff"') < html.index('id="approve"')
    assert f'href="/jobs/{job_id}/review?change=new"' in html or 'name="change"' in html
