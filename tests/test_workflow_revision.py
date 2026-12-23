"""Revised upload -> review -> publish -> schedule workflow."""
import datetime as dt
import pathlib
import re
import sys

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import assignments
import config
import daemon
import db
import diff_runner
import directory
import job_publisher
import job_runner
import jobs
import notify
import worker
from webapp import security
from webapp.app import create_app

PASSWORD_HASH = security.hash_password("s3cret")
TOKEN_RE = re.compile(r'name="csrf_token" value="([^"]+)"')

CSV = (
    "Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur,Effective Date\n"
    "1201200,0.0020,0.0020,12,6,2027-01-01\n"
    "1201201,0.0005,0.0005,12,6,2027-01-01\n"
).encode()


class _DirPortal:
    def list_carriers(self):
        return [{"id": 59, "name": "BTCL Test Carrier"}]

    def list_trunks(self):
        return [{"id": 87, "carrier_id": 59, "name": "BTCL TNT TRUNK",
                 "rate_deck_id": 203}]


class _ActivePortal:
    def get_trunk_active_deck_id(self, trunk_id):
        return 203

    def get_deck_rows(self, deck_id):
        return []


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setattr(config, "WEB_USERNAME", "admin")
    monkeypatch.setattr(config, "WEB_PASSWORD_HASH", PASSWORD_HASH)
    monkeypatch.setattr(config, "WEB_SECRET_KEY", "test-secret-key")
    monkeypatch.setattr(config, "WEB_COOKIE_SECURE", False)
    monkeypatch.setattr(security, "login_throttle", security.LoginThrottle())
    monkeypatch.setattr(security, "password_throttle", security.LoginThrottle())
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


def _ready_job(tmp_path, *, confirmed=1):
    directory.sync_trunks(_DirPortal(), now="2026-12-15T10:00:00Z")
    job_id = jobs.create_job(trunk_id=87, status="received")
    path = tmp_path / "deck.csv"
    path.write_text(CSV.decode(), encoding="utf-8")
    jobs.add_file(job_id, role="original", path=str(path), sha256="x" * 64,
                  size_bytes=len(CSV), original_name="deck.csv")
    assert job_runner.process_job(job_id, now="2026-12-15T10:00:00Z") == "ready_for_review"
    jobs.update_job_fields(job_id, billing_cycle_confirmed=confirmed)
    diff_runner.compute_diff(_ActivePortal(), job_id, now="2026-12-15T12:00:00Z")
    return job_id


# --- upload auto-start and no repeated processing -------------------------

def test_upload_auto_starts_processing_once(client, monkeypatch):
    directory.sync_trunks(_DirPortal(), now="2026-12-15T10:00:00Z")
    _login(client)
    token = _token(client.get("/upload").text)
    response = client.post("/upload", data={
        "csrf_token": token, "trunk_id": "87", "effective_date": "2027-01-01",
        "billing_cycle": "12/6",
    }, files={"files": ("deck.csv", CSV, "text/csv")})

    assert response.status_code == 303
    assert "?notice=" not in response.headers["location"]
    job_id = int(response.headers["location"].rsplit("/", 1)[1])
    job = jobs.get_job(job_id)
    assert job["status"] == "received"
    assert job["billing_cycle_confirmed"] == 1  # submitted cycle is confirmed at upload

    calls = []
    original = job_runner.process_job

    def counted(job_id_arg, **kwargs):
        calls.append(job_id_arg)
        return original(job_id_arg, **kwargs)

    monkeypatch.setattr(job_runner, "process_job", counted)

    from contextlib import nullcontext

    def portal_session():
        return nullcontext(_ActivePortal())

    daemon.tick(portal_factory=portal_session, now="2026-12-15T10:00:00Z")
    assert jobs.get_job(job_id)["status"] == "ready_for_review"
    assert calls == [job_id]
    converted = [f for f in jobs.list_files(job_id) if f["role"] == "converted"]
    assert len(converted) == 1

    # Later ticks and direct retries never process the same file again.
    daemon.tick(portal_factory=portal_session, now="2026-12-15T10:01:00Z")
    assert original(job_id) == "ready_for_review"
    assert calls == [job_id]
    assert len([f for f in jobs.list_files(job_id) if f["role"] == "converted"]) == 1

    # Saving inputs after processing marks them stale but never auto-requeues conversion.
    before = jobs.get_job(job_id)["status"]
    save_token = _token(client.get(f"/jobs/{job_id}/review").text)
    saved = client.post(f"/jobs/{job_id}/upload", data={
        "csrf_token": save_token, "trunk_id": "87", "effective_date": "2027-02-02",
        "billing_cycle": "12/6", "confirm_billing_cycle": "1", "next": "review"})
    assert saved.status_code == 303
    assert saved.headers["location"] == f"/jobs/{job_id}/review?notice=inputs_changed"
    assert jobs.get_job(job_id)["status"] == before
    assert jobs.reprocess_needed(jobs.get_job(job_id), jobs.list_files(job_id))
    daemon.tick(portal_factory=portal_session, now="2026-12-15T10:02:00Z")
    assert calls == [job_id]


def test_duplicate_upload_confirm_reuses_staged_files_without_reselecting(client):
    directory.sync_trunks(_DirPortal(), now="2026-12-15T10:00:00Z")
    _login(client)
    first = client.post("/upload", data={
        "csrf_token": _token(client.get("/upload").text), "trunk_id": "87",
        "billing_cycle": "12/6",
    }, files={"files": ("deck.csv", CSV, "text/csv")})
    assert first.status_code == 303
    first_id = int(first.headers["location"].split("?", 1)[0].rsplit("/", 1)[1])

    duplicate = client.post("/upload", data={
        "csrf_token": _token(client.get("/upload").text), "trunk_id": "87",
        "billing_cycle": "12/6",
    }, files={"files": ("deck.csv", CSV, "text/csv")})
    assert duplicate.status_code == 200
    assert "Duplicate file" in duplicate.text
    assert f"#{first_id}" in duplicate.text
    token_match = re.search(r'name="upload_token" value="([^"]+)"', duplicate.text)
    assert token_match
    assert len(jobs.list_jobs()) == 1

    confirmed = client.post("/upload", data={
        "csrf_token": _token(duplicate.text), "trunk_id": "87",
        "billing_cycle": "12/6", "confirm_duplicate": "1",
        "upload_token": token_match.group(1),
    })
    assert confirmed.status_code == 303
    assert len(jobs.list_jobs()) == 2
    second = jobs.list_jobs()[-1]
    assert second["status"] == "received"
    assert jobs.list_files(second["id"])[0]["sha256"] == jobs.list_files(first_id)[0]["sha256"]


# --- approval + schedule choice in one step --------------------------------

def test_review_approves_publish_only_and_activate_owns_scheduling(client, tmp_path):
    job_id = _ready_job(tmp_path)
    _login(client)
    html = client.get(f"/jobs/{job_id}/review").text
    assert 'name="deck_type"' in html
    assert 'name="activation"' not in html
    assert 'name="activate_date"' not in html
    assert 'name="activate_time"' not in html
    assert "Approve &amp; Publish" in html
    assert "Approved" not in html

    response = client.post(f"/jobs/{job_id}/approve", data={
        "csrf_token": _token(html), "deck_type": "full"})
    assert response.status_code == 303
    assert response.headers["location"] == f"/jobs/{job_id}?notice=approved"
    job = jobs.get_job(job_id)
    assert job["status"] == "approved"
    assert job["activation_mode"] == "later"
    assert job["planned_run_at"] is None
    assert job["activate_now"] == 0

    # The Activate step owns publishing progress until the deck verifies.
    publishing = client.get(f"/jobs/{job_id}/activate").text
    assert "Publishing Deck To The Switch" in publishing
    assert "activating immediately once verified" not in publishing
    assert 'name="activate_date"' not in publishing
    assert client.get(f"/jobs/{job_id}/publish").headers["location"] == (
        f"/jobs/{job_id}/activate")

    # Once uploaded, Activate owns both immediate activation and scheduling.
    jobs.transition(job_id, "uploaded", action="uploaded", actor="system",
                    conn=None)
    activate = client.get(f"/jobs/{job_id}/activate").text
    assert "Activate Now" in activate
    assert f'action="/jobs/{job_id}/activate-now"' in activate
    assert 'name="activate_date"' in activate and 'name="activate_time"' in activate
    assert f'hx-get="/jobs/{job_id}/partial/schedule-echo"' in activate


def test_approve_scheduled_validates_time_and_replacement(client, tmp_path):
    job_id = _ready_job(tmp_path)
    assignments.schedule(deck_id=999, deck_name="Other", trunk_id=87,
                         trunk_name="BTCL TNT TRUNK", run_at="2099-05-05T05:05:00Z")
    _login(client)
    token = _token(client.get(f"/jobs/{job_id}/review").text)

    past = client.post(f"/jobs/{job_id}/approve", data={
        "csrf_token": token, "deck_type": "full", "activation": "scheduled",
        "activate_date": "2020-01-01", "activate_time": "00:00"})
    assert past.status_code == 400 and "at least 2 minutes" in past.text

    conflict = client.post(f"/jobs/{job_id}/approve", data={
        "csrf_token": token, "deck_type": "full", "activation": "scheduled",
        "activate_date": "2099-06-01", "activate_time": "12:30"})
    assert conflict.status_code == 400 and "Replace existing schedule" in conflict.text

    replaced = client.post(f"/jobs/{job_id}/approve", data={
        "csrf_token": token, "deck_type": "full", "activation": "scheduled",
        "activate_date": "2099-06-01", "activate_time": "12:30",
        "replace_existing": "1"})
    assert replaced.status_code == 303
    job = jobs.get_job(job_id)
    assert job["planned_run_at"] == "2099-06-01T12:30:00Z"
    assert job["activation_replace"] == 1


def test_publish_auto_schedules_after_verification(tmp_path):
    job_id = _ready_job(tmp_path)
    jobs.update_job_fields(job_id, activation_mode="scheduled",
                           planned_run_at="2099-06-01T12:30:00Z")
    jobs.transition(job_id, "approved", action="approved", actor="admin")
    job = jobs.get_job(job_id)
    conn = db.connect()
    try:
        status = job_publisher._finish_uploaded(
            None, job, job_id, 412, "BTCL TNT 01/01/2027",
            {"id": 87, "name": "BTCL TNT TRUNK"}, conn,
            rows=2, resumed=False, now="2026-12-15T12:00:00Z")
    finally:
        conn.close()
    assert status == "scheduled"
    assert jobs.get_job(job_id)["status"] == "scheduled"
    pending = [row for row in assignments.list_all()
               if row.get("job_id") == job_id and row["status"] == assignments.PENDING]
    assert len(pending) == 1
    assert pending[0]["run_at"] == "2099-06-01T12:30:00Z"


def test_publish_does_not_fire_a_planned_time_that_passed(tmp_path):
    job_id = _ready_job(tmp_path)
    jobs.transition(job_id, "approved", action="approved", actor="admin")
    jobs.transition(job_id, "uploaded", action="uploaded", actor="system")
    conn = db.connect()
    try:
        status = job_publisher._schedule_after_publish(
            job_id, 412, "Deck", {"id": 87, "name": "BTCL TNT TRUNK"}, conn,
            "2026-12-15T12:00:00Z", replace=False, now="2026-12-15T12:05:00Z")
    finally:
        conn.close()
    assert status == "uploaded"
    assert jobs.get_job(job_id)["status"] == "uploaded"
    assert assignments.list_all() == []
    actions = [event["action"] for event in jobs.events_for(job_id)]
    assert "planned_time_passed" in actions


# --- failure stages: retry publish and reschedule activation ----------------

def test_failed_publish_can_retry_without_reconversion(client, tmp_path):
    job_id = _ready_job(tmp_path)
    jobs.transition(job_id, "approved", action="approved", actor="admin")
    jobs.transition(job_id, "failed", action="publish_failed", actor="system",
                    failure_reason="switch upload failed", failure_stage="publish")
    _login(client)

    page = client.get(f"/jobs/{job_id}").text
    assert "Retry Publish" in page
    assert f'action="/jobs/{job_id}/retry-publish"' in page
    dashboard = client.get("/dashboard").text
    assert "Retry publish" in dashboard

    retried = client.post(f"/jobs/{job_id}/retry-publish",
                          data={"csrf_token": _token(page)})
    assert retried.status_code == 303
    job = jobs.get_job(job_id)
    assert job["status"] == "approved"
    assert job["failure_reason"] is None and job["failure_stage"] is None
    assert jobs.events_for(job_id)[-1]["action"] == "publish_retry"


def test_permanent_activation_failure_marks_task_failed_and_reschedules(client, tmp_path):
    directory.sync_trunks(_DirPortal(), now="2026-12-15T10:00:00Z")
    job_id = jobs.create_job(status="scheduled", trunk_id=87)
    jobs.update_job_fields(job_id, switch_deck_id=412,
                           requested_deck_name="BTCL TNT 02/02/2027")
    assignments.schedule(job_id=job_id, deck_id=412, deck_name="BTCL TNT 02/02/2027",
                         trunk_id=87, trunk_name="BTCL TNT TRUNK",
                         run_at="2026-12-15T09:00:00Z")

    class FailingPortal:
        def get_trunk(self, trunk_id):
            return {"id": 87, "name": "BTCL TNT TRUNK", "rate_deck_id": 203}

        def get_deck(self, deck_id):
            return {"id": deck_id, "name": "deck", "rate_count": 2, "enabled": True}

        def assign_rate_deck(self, trunk_id, deck_id):
            from portal import PortalContractError
            raise PortalContractError("assign failed (404)", action="assign",
                                      method="PATCH", path="carrier-trunks/87",
                                      status=404, kind="endpoint_moved")

    results = worker.run_due(FailingPortal(), now="2026-12-15T10:00:00Z")
    assert results and results[0]["status"] == assignments.FAILED
    job = jobs.get_job(job_id)
    assert job["status"] == "failed" and job["failure_stage"] == "activation"
    assert "assign failed" in job["failure_reason"]

    _login(client)
    dashboard = client.get("/dashboard").text
    assert "Reschedule activation" in dashboard
    page = client.get(f"/jobs/{job_id}").text
    assert "Activation Failed" in page and 'name="activate_date"' in page
    response = client.post(f"/jobs/{job_id}/schedule", data={
        "csrf_token": _token(page), "activate_date": "2099-06-01",
        "activate_time": "12:30"})
    assert response.status_code == 303
    assert jobs.get_job(job_id)["status"] == "scheduled"
    assert jobs.events_for(job_id)[-1]["action"] == "activation_rescheduled"


# --- display, steps and schedule page ---------------------------------------

def test_job_root_opens_the_current_actionable_step(client, tmp_path):
    job_id = _ready_job(tmp_path)
    _login(client)

    review = client.get(f"/jobs/{job_id}")
    assert review.status_code == 200
    assert 'name="deck_type"' in review.text
    assert "Rate Deck Information" in review.text
    assert f'href="/jobs/{job_id}/upload"' in review.text
    assert 'name="next" value="review"' not in review.text

    jobs.transition(job_id, "approved", action="approved", actor="admin")
    publish = client.get(f"/jobs/{job_id}")
    assert "Publishing Deck To The Switch" in publish.text
    assert 'name="activate_date"' not in publish.text
    jobs.transition(job_id, "uploaded", action="uploaded", actor="system")
    schedule = client.get(f"/jobs/{job_id}")
    assert "Schedule Activation" in schedule.text and 'name="activate_date"' in schedule.text


def test_activate_unavailable_is_full_width_with_friendly_status(client, tmp_path):
    job_id = _ready_job(tmp_path)
    _login(client)

    html = client.get(f"/jobs/{job_id}/activate").text

    assert 'class="task-two-col no-side"' in html
    assert "Activation Not Available Yet" in html
    assert "This task is <strong>Ready for review</strong>" in html
    assert "This task is <strong>ready_for_review</strong>" not in html


def test_breadcrumb_uses_two_workflow_steps(client, tmp_path):
    job_id = _ready_job(tmp_path)
    _login(client)
    html = client.get(f"/jobs/{job_id}/review").text
    for label, path in (("Review Deck", "review"), ("Activate", "activate")):
        assert f'href="/jobs/{job_id}/{path}"' in html
        assert f">{label}</a>" in html
    assert ">Upload Files</a>" not in html and ">Publish</a>" not in html
    assert f'href="/jobs/{job_id}/graph"' in html  # Review Deck reference tab
    assert f'href="/jobs/{job_id}/preview"' in html
    assert f'href="/jobs/{job_id}/mapping"' not in html  # normal task needs no mapping tab
    assert f'href="/jobs/{job_id}/review" aria-current="page"' in html


def test_schedule_form_prefills_current_time_and_smart_default(client, tmp_path):
    job_id = _ready_job(tmp_path)
    _login(client)
    html = client.get(f"/jobs/{job_id}/upload").text
    assert 'value="2027-01-01"' in html  # effective date from the uploaded task

    directory.sync_trunks(_DirPortal(), now="2026-12-15T10:00:00Z")
    scheduled = jobs.create_job(status="scheduled", trunk_id=87)
    jobs.update_job_fields(scheduled, switch_deck_id=412,
                           effective_date="2020-01-01")
    assignments.schedule(job_id=scheduled, deck_id=412, deck_name="Deck", trunk_id=87,
                         trunk_name="BTCL TNT TRUNK", run_at="2099-06-01T12:30:00Z")
    page = client.get(f"/jobs/{scheduled}/activate").text
    assert 'value="2099-06-01"' in page and 'value="12:30"' in page

    past_dated = jobs.create_job(status="uploaded", trunk_id=87)
    jobs.update_job_fields(past_dated, switch_deck_id=413, effective_date="2020-01-01")
    page = client.get(f"/jobs/{past_dated}/activate").text
    default_day = re.search(r'name="activate_date" value="([^"]+)"', page).group(1)
    assert dt.date.fromisoformat(default_day) >= dt.datetime.now(dt.timezone.utc).date()


def test_schedule_page_separates_upcoming_awaiting_and_history(client):
    directory.sync_trunks(_DirPortal(), now="2026-12-15T10:00:00Z")
    scheduled = jobs.create_job(status="scheduled", trunk_id=87)
    jobs.update_job_fields(scheduled, requested_deck_name="Scheduled Deck")
    assignments.schedule(job_id=scheduled, deck_id=412, deck_name="Scheduled Deck",
                         trunk_id=87, trunk_name="BTCL TNT TRUNK",
                         run_at="2099-06-01T12:30:00Z")
    uploaded = jobs.create_job(status="uploaded", trunk_id=87)
    jobs.update_job_fields(uploaded, requested_deck_name="Awaiting Deck")
    failed_processing = jobs.create_job(status="failed", trunk_id=87)
    jobs.update_job_fields(failed_processing, requested_deck_name="Failed Upload Deck",
                           failure_stage="processing", failure_reason="bad layout")
    failed_activation = jobs.create_job(status="failed", trunk_id=87)
    jobs.update_job_fields(failed_activation, requested_deck_name="Failed Activation Deck",
                           failure_stage="activation", failure_reason="assign failed")
    _login(client)

    upcoming = client.get("/schedule").text
    assert "Scheduled Deck" in upcoming
    assert "Awaiting Deck" not in upcoming
    assert "Failed Upload Deck" not in upcoming
    assert upcoming.count("Change scheduled activation") == 0
    assert upcoming.count('id="trunk"') <= 1

    awaiting = client.get("/schedule?tab=awaiting").text
    assert "Awaiting Deck" in awaiting and "Scheduled Deck" not in awaiting

    history = client.get("/schedule?tab=history").text
    assert "Failed Activation Deck" in history
    assert "Failed Upload Deck" not in history

    modal = client.get(f"/schedule?change_job={scheduled}").text
    assert modal.count("Change scheduled activation") == 1
    assert modal.count('id="activate_date"') == 1
    assert modal.count('id="activate_time"') == 1
    assert modal.count('<label class="search-field" for="q">') == 1


def test_dashboard_labels_and_contextual_actions(client):
    directory.sync_trunks(_DirPortal(), now="2026-12-15T10:00:00Z")
    scheduled = jobs.create_job(status="scheduled", trunk_id=87)
    jobs.update_job_fields(scheduled, requested_deck_name="Next Scheduled")
    assignments.schedule(job_id=scheduled, deck_id=412, deck_name="Next Scheduled",
                         trunk_id=87, trunk_name="BTCL TNT TRUNK",
                         run_at="2099-06-01T12:30:00Z")
    uploaded = jobs.create_job(status="uploaded", trunk_id=87)
    jobs.update_job_fields(uploaded, requested_deck_name="Needs A Time")
    _login(client)

    html = client.get("/dashboard").text
    assert "Scheduled" in html and "Awaiting schedule" in html
    assert "Set activation time" in html
    assert "Activates 01 Jun · 12:30 UTC" in html
    assert f'href="/jobs/{scheduled}/activate"' in html
    assert f'href="/jobs/{uploaded}/activate"' in html


# --- activation notification ------------------------------------------------

def test_successful_activation_notifies_deck_activated(monkeypatch):
    directory.sync_trunks(_DirPortal(), now="2026-12-15T10:00:00Z")
    job_id = jobs.create_job(status="scheduled", trunk_id=87)
    jobs.update_job_fields(job_id, switch_deck_id=412,
                           requested_deck_name="BTCL TNT 02/02/2027")
    assignments.schedule(job_id=job_id, deck_id=412, deck_name="BTCL TNT 02/02/2027",
                         trunk_id=87, trunk_name="BTCL TNT TRUNK",
                         run_at="2026-12-15T09:00:00Z")

    class SuccessPortal:
        def __init__(self):
            self.trunk = {"id": 87, "name": "BTCL TNT TRUNK", "rate_deck_id": 203}

        def get_trunk(self, trunk_id):
            return dict(self.trunk)

        def get_deck(self, deck_id):
            return {"id": deck_id, "name": "deck", "rate_count": 2, "enabled": True}

        def assign_rate_deck(self, trunk_id, deck_id):
            self.trunk["rate_deck_id"] = deck_id
            return {"id": trunk_id, "rate_deck_id": deck_id, "reload_pushed": True}

    sent = []
    monkeypatch.setattr(notify, "send",
                        lambda event, message, **kw: sent.append((event, message, kw)) or {"sent": True})
    portal = SuccessPortal()
    results = worker.run_due(portal, now="2026-12-15T10:00:00Z")

    assert results and results[0]["status"] == assignments.DONE
    assert portal.trunk["rate_deck_id"] == 412
    assert jobs.get_job(job_id)["status"] == "active"
    activated = [item for item in sent if item[0] == "deck_activated"]
    assert len(activated) == 1
    event, message, kw = activated[0]
    assert "BTCL TNT 02/02/2027" in message and "#412" in message
    assert "BTCL TNT TRUNK" in message and "deck #203" in message
    assert kw["level"] == "info" and kw["job_id"] == job_id
    details = kw["details"]
    assert details["deck_id"] == 412 and details["deck_name"] == "BTCL TNT 02/02/2027"
    assert details["trunk_id"] == 87 and details["trunk_name"] == "BTCL TNT TRUNK"
    assert details["previous_deck_id"] == 203
    assert details["assignment_id"] == results[0]["job_id"]
    assert details["dashboard_job_id"] == job_id
    assert details["reload_pushed"] is True


def test_unlinked_scheduled_activation_also_notifies(monkeypatch):
    class SuccessPortal:
        def __init__(self):
            self.trunk = {"id": 87, "name": "BTCL TNT TRUNK", "rate_deck_id": 203}

        def get_trunk(self, trunk_id):
            return dict(self.trunk)

        def get_deck(self, deck_id):
            return {"id": deck_id, "name": "deck", "rate_count": 2, "enabled": True}

        def assign_rate_deck(self, trunk_id, deck_id):
            self.trunk["rate_deck_id"] = deck_id
            return {"id": trunk_id, "rate_deck_id": deck_id}

    assignment_id = assignments.schedule(
        deck_id=777, deck_name="CLI scheduled deck", trunk_id=87,
        trunk_name="BTCL TNT TRUNK", run_at="2026-12-15T09:00:00Z")
    sent = []
    monkeypatch.setattr(notify, "send",
                        lambda event, message, **kw: sent.append((event, message, kw)) or {"sent": True})

    results = worker.run_due(SuccessPortal(), now="2026-12-15T10:00:00Z")

    assert results and results[0]["status"] == assignments.DONE
    assert results[0]["job_id"] == assignment_id
    event, message, kw = [item for item in sent if item[0] == "deck_activated"][0]
    assert "CLI scheduled deck" in message
    assert kw["job_id"] is None
    assert kw["details"]["dashboard_job_id"] is None
    assert kw["details"]["previous_deck_id"] == 203


def test_archive_hides_active_task_from_dashboard_and_can_be_restored(client):
    directory.sync_trunks(_DirPortal(), now="2026-12-15T10:00:00Z")
    active = jobs.create_job(status="active", trunk_id=87)
    jobs.update_job_fields(active, requested_deck_name="Archived Live Deck")
    other = jobs.create_job(status="active", trunk_id=87)
    jobs.update_job_fields(other, requested_deck_name="Visible Live Deck")
    _login(client)

    page = client.get(f"/jobs/{active}/upload").text
    assert f'action="/jobs/{active}/archive"' in page
    token = _token(page)
    archived = client.post(f"/jobs/{active}/archive", data={"csrf_token": token})
    assert archived.status_code == 303
    assert archived.headers["location"].endswith("?notice=task_archived")
    job = jobs.get_job(active)
    assert job["archived_at"]
    assert jobs.status_counts()["active"] == 1
    assert jobs.status_counts(include_archived=True)["active"] == 2

    dashboard = client.get("/dashboard").text
    assert "Visible Live Deck" in dashboard and "Archived Live Deck" not in dashboard
    with_archived = client.get("/dashboard?archived=1").text
    assert "Visible Live Deck" in with_archived and "Archived Live Deck" in with_archived
    assert "Include archived" in with_archived

    archived_page = client.get(f"/jobs/{active}/upload").text
    assert "Archived" in archived_page and f'action="/jobs/{active}/unarchive"' in archived_page
    restored = client.post(f"/jobs/{active}/unarchive",
                           data={"csrf_token": _token(archived_page)})
    assert restored.status_code == 303
    assert restored.headers["location"].endswith("?notice=task_unarchived")
    assert jobs.get_job(active)["archived_at"] is None
    assert "Archived Live Deck" in client.get("/dashboard").text


def test_archive_rejects_non_completed_status_and_requires_csrf(client):
    directory.sync_trunks(_DirPortal(), now="2026-12-15T10:00:00Z")
    scheduled = jobs.create_job(status="scheduled", trunk_id=87)
    _login(client)
    token = _token(client.get(f"/jobs/{scheduled}/upload").text)
    assert client.post(f"/jobs/{scheduled}/archive",
                       data={"csrf_token": token}).status_code == 409
    active = jobs.create_job(status="active", trunk_id=87)
    assert client.post(f"/jobs/{active}/archive").status_code == 403


def test_unknown_paths_return_404_for_anonymous_requests(app):
    from fastapi.testclient import TestClient as _Client

    anon = _Client(app, follow_redirects=False)
    for path in ("/health", "/healthz"):
        assert anon.get(path).status_code == 200
    unknown = anon.get("/v1/models")
    assert unknown.status_code == 404 and unknown.json() == {"detail": "Not Found"}
    assert anon.get("/definitely-not-a-route").status_code == 404
    assert anon.get("/settings").status_code == 303


def test_activate_page_can_queue_immediate_activation(client, tmp_path):
    job_id = _ready_job(tmp_path)
    jobs.update_job_fields(job_id, switch_deck_id=412,
                           requested_deck_name="BTCL TNT 01/01/2027")
    jobs.transition(job_id, "approved", action="approved", actor="admin")
    jobs.transition(job_id, "uploaded", action="uploaded", actor="system")
    _login(client)

    page = client.get(f"/jobs/{job_id}/activate").text
    assert "Activate Now" in page
    assert f'action="/jobs/{job_id}/activate-now"' in page
    assert 'name="activate_date"' in page

    response = client.post(f"/jobs/{job_id}/activate-now",
                           data={"csrf_token": _token(page)})
    assert response.status_code == 303
    assert response.headers["location"] == (
        f"/jobs/{job_id}/activate?notice=activation_now_queued")

    job = jobs.get_job(job_id)
    assert job["status"] == "scheduled"
    rows = [row for row in assignments.list_all()
            if row.get("job_id") == job_id and row["status"] == assignments.PENDING]
    assert len(rows) == 1
    assert rows[0]["run_at"] <= dt.datetime.now(dt.timezone.utc).strftime(
        config.UTC_FORMAT)
    assert jobs.events_for(job_id)[-1]["action"] == "activate_now"
