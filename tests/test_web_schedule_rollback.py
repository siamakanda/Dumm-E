"""D5 schedule/cancel/rollback panels, UTC echo, guards, double-click, system commands."""
import datetime as dt
import json
import pathlib
import re
import sys

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import assignments
import commands
import config
import deck_ownership
import directory
import jobs
from webapp import security
from webapp.app import create_app

PASSWORD_HASH = security.hash_password("s3cret")
TOKEN_RE = re.compile(r'name="csrf_token" value="([^"]+)"')


class _DirPortal:
    def list_carriers(self):
        return [{"id": 59, "name": "BTCL Test Carrier"}]

    def list_trunks(self):
        return [{"id": 87, "carrier_id": 59, "name": "BTCL TNT TRUNK",
                 "rate_deck_id": 203}]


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


def _seed_trunk():
    directory.sync_trunks(_DirPortal(), now="2026-12-15T10:00:00Z")


def _make_job(status="uploaded", *, deck_id=412, name="BTCL TNT 02/02/2027",
              run_at="2027-06-01T12:30:00Z", previous_deck_id=203):
    _seed_trunk()
    job_id = jobs.create_job(status=status, trunk_id=87)
    fields = {"requested_deck_name": name, "switch_deck_id": deck_id}
    if status in ("active",):
        fields["previous_deck_id"] = previous_deck_id
    jobs.update_job_fields(job_id, **fields)
    if status == "scheduled":
        assignments.schedule(job_id=job_id, deck_id=deck_id, deck_name=name,
                             trunk_id=87, trunk_name="BTCL TNT TRUNK", run_at=run_at)
    if status == "active":
        assignment_id = assignments.schedule(
            job_id=job_id, deck_id=deck_id, deck_name=name, trunk_id=87,
            trunk_name="BTCL TNT TRUNK", run_at="2027-05-01T00:00:00Z")
        conn = assignments.connect()
        try:
            assignments.set_previous_deck(assignment_id, previous_deck_id, conn=conn)
            assignments.claim(assignment_id, "2027-05-01T00:00:00Z", conn=conn,
                              trunk_id=87)
            assignments.finish(assignment_id, assignments.DONE, conn=conn)
        finally:
            conn.close()
    return job_id


def _pending(trunk_id=87):
    return assignments.pending_for_trunk(trunk_id)


# --- schedule panel ---------------------------------------------------------

def test_schedule_panel_renders_for_uploaded_j_job(client):
    job_id = _make_job("uploaded")
    _login(client)

    html = client.get(f"/jobs/{job_id}/schedule").text

    assert "Schedule Activation" in html
    assert "Activate Now" in html
    assert "All times are UTC" in html
    assert "BTCL TNT 02/02/2027" in html and "#412" in html
    assert "BTCL TNT TRUNK" in html
    assert "Schedule Activation" in html
    assert 'name="activate_date"' in html and 'name="activate_time"' in html
    assert "Will activate at" in html
    assert "/partial/schedule-echo" in html
    assert 'name="replace_existing"' not in html


def test_schedule_panel_names_an_existing_pending_schedule(client):
    first = _make_job("scheduled", run_at="2027-05-05T05:05:00Z")
    second = _make_job("uploaded", deck_id=413, name="BTCL TNT 03/03/2027")
    _login(client)

    html = client.get(f"/jobs/{second}/schedule").text

    assert "Another Schedule Is Pending" in html
    assert "BTCL TNT 02/02/2027" in html
    assert f"Job {first}" in html and "2027-05-05T05:05:00Z" in html
    assert 'name="replace_existing"' in html
    assert "Replace Existing Schedule" in html


def test_schedule_echo_endpoint(client):
    job_id = _make_job("uploaded")
    _login(client)

    good = client.get(f"/jobs/{job_id}/partial/schedule-echo"
                      "?activate_date=2099-06-01&activate_time=12:30")
    assert good.status_code == 200
    assert "Will activate at 2099-06-01T12:30:00Z" in good.text
    assert "in " in good.text

    bad_date = client.get(f"/jobs/{job_id}/partial/schedule-echo"
                          "?activate_date=nope&activate_time=12:30")
    assert "valid date" in bad_date.text
    bad_time = client.get(f"/jobs/{job_id}/partial/schedule-echo"
                          "?activate_date=2099-06-01&activate_time=25:99")
    assert "HH:MM" in bad_time.text


def test_schedule_errors_preserve_submitted_date_and_time(client):
    job_id = _make_job("uploaded")
    _login(client)
    token = _token(client.get(f"/jobs/{job_id}").text)

    response = client.post(f"/jobs/{job_id}/schedule", data={
        "csrf_token": token, "activate_date": "2020-01-01", "activate_time": "09:45"})

    assert response.status_code == 400
    assert 'value="2020-01-01"' in response.text
    assert 'value="09:45"' in response.text
    assert "at least 2 minutes" in response.text


def test_schedule_creates_pending_assignment_and_moves_job(client):
    job_id = _make_job("uploaded")
    _login(client)
    token = _token(client.get(f"/jobs/{job_id}").text)

    response = client.post(f"/jobs/{job_id}/schedule", data={
        "csrf_token": token, "activate_date": "2099-06-01", "activate_time": "12:30"})

    assert response.status_code == 303
    assert response.headers["location"] == f"/jobs/{job_id}/activate?notice=scheduled"
    rows = _pending()
    assert len(rows) == 1
    row = rows[0]
    assert row["job_id"] == job_id and row["deck_id"] == 412
    assert row["trunk_id"] == 87 and row["run_at"] == "2099-06-01T12:30:00Z"
    job = jobs.get_job(job_id)
    assert job["status"] == "scheduled"
    event = jobs.events_for(job_id)[-1]
    assert event["action"] == "scheduled" and event["actor"] == "admin"
    page = client.get(f"/jobs/{job_id}/schedule").text
    assert "Current Schedule:" in page and "2099-06-01T12:30:00Z" in page
    assert "Cancel Schedule" in page
    assert 'data-confirm="Cancel this scheduled activation?"' in page
    assert '<details class="schedule-edit-panel">' in page
    assert "Edit Schedule" in page and "Save Schedule" in page
    assert "Scheduled Activation" in page
    assert "Another Schedule Is Pending" not in page
    assert 'name="replace_existing"' not in page
    assert "Cancel Schedule leaves the verified deck uploaded" in page


def test_schedule_rejects_past_soon_and_malformed_times(client):
    job_id = _make_job("uploaded")
    _login(client)
    token = _token(client.get(f"/jobs/{job_id}").text)

    past = client.post(f"/jobs/{job_id}/schedule", data={
        "csrf_token": token, "activate_date": "2020-01-01", "activate_time": "00:00"})
    assert past.status_code == 400 and "at least 2 minutes" in past.text

    soon = dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=1)
    too_soon = client.post(f"/jobs/{job_id}/schedule", data={
        "csrf_token": token, "activate_date": soon.strftime("%Y-%m-%d"),
        "activate_time": soon.strftime("%H:%M")})
    assert too_soon.status_code == 400 and "at least 2 minutes" in too_soon.text

    bad_date = client.post(f"/jobs/{job_id}/schedule", data={
        "csrf_token": token, "activate_date": "not-a-date", "activate_time": "00:00"})
    assert bad_date.status_code == 400 and "valid date" in bad_date.text

    bad_time = client.post(f"/jobs/{job_id}/schedule", data={
        "csrf_token": token, "activate_date": "2099-06-01", "activate_time": "99:99"})
    assert bad_time.status_code == 400 and "HH:MM" in bad_time.text

    assert _pending() == []
    assert jobs.get_job(job_id)["status"] == "uploaded"


def test_schedule_state_guard_and_csrf(client):
    job_id = _make_job("ready_for_review")
    _login(client)
    token = _token(client.get(f"/jobs/{job_id}").text)

    wrong = client.post(f"/jobs/{job_id}/schedule", data={
        "csrf_token": token, "activate_date": "2099-06-01", "activate_time": "00:00"})
    assert wrong.status_code == 409

    uploaded = _make_job("uploaded")
    missing_csrf = client.post(f"/jobs/{uploaded}/schedule", data={
        "activate_date": "2099-06-01", "activate_time": "00:00"})
    assert missing_csrf.status_code == 403


def test_existing_pending_schedule_blocks_until_replace_is_ticked(client):
    first = _make_job("scheduled", run_at="2099-05-05T05:05:00Z")
    second = _make_job("uploaded", deck_id=413, name="BTCL TNT 03/03/2027")
    _login(client)
    token = _token(client.get(f"/jobs/{second}").text)
    body = {"csrf_token": token, "activate_date": "2099-06-01",
            "activate_time": "12:30"}

    blocked = client.post(f"/jobs/{second}/schedule", data=body)
    assert blocked.status_code == 400
    assert "pending schedule already exists" in blocked.text
    assert len(_pending()) == 1 and _pending()[0]["job_id"] == first

    replaced = client.post(f"/jobs/{second}/schedule",
                           data={**body, "replace_existing": "1"})
    assert replaced.status_code == 303
    rows = _pending()
    assert len(rows) == 1 and rows[0]["job_id"] == second and rows[0]["deck_id"] == 413
    cancelled = [r for r in assignments.list_all() if r["job_id"] == first]
    assert cancelled[0]["status"] == assignments.CANCELLED
    assert jobs.get_job(first)["status"] == "uploaded"
    assert jobs.events_for(first)[-1]["action"] == "schedule_replaced"
    assert jobs.get_job(second)["status"] == "scheduled"


def test_replacing_a_jobs_own_schedule_keeps_it_scheduled(client):
    job_id = _make_job("scheduled", run_at="2099-05-05T05:05:00Z")
    _login(client)
    page = client.get(f"/jobs/{job_id}").text
    assert "Another Schedule Is Pending" not in page
    assert 'name="replace_existing"' not in page
    token = _token(page)

    response = client.post(f"/jobs/{job_id}/schedule", data={
        "csrf_token": token, "activate_date": "2099-06-01", "activate_time": "12:30"})

    assert response.status_code == 303
    assert response.headers["location"] == (
        f"/jobs/{job_id}/activate?notice=activation_rescheduled")
    rows = _pending()
    assert len(rows) == 1 and rows[0]["run_at"] == "2099-06-01T12:30:00Z"
    assert jobs.get_job(job_id)["status"] == "scheduled"
    assert jobs.events_for(job_id)[-1]["action"] == "schedule_replaced"


# --- cancel -----------------------------------------------------------------

def test_cancel_returns_the_job_to_uploaded(client):
    job_id = _make_job("scheduled")
    _login(client)
    token = _token(client.get(f"/jobs/{job_id}").text)

    response = client.post(f"/jobs/{job_id}/schedule/cancel",
                           data={"csrf_token": token})

    assert response.status_code == 303
    assert assignments.list_all()[0]["status"] == assignments.CANCELLED
    job = jobs.get_job(job_id)
    assert job["status"] == "uploaded"
    assert jobs.events_for(job_id)[-1]["action"] == "schedule_cancelled"


def test_cancel_rejects_non_pending_and_wrong_status(client):
    uploaded = _make_job("uploaded")
    _login(client)
    token = _token(client.get(f"/jobs/{uploaded}").text)
    assert client.post(f"/jobs/{uploaded}/schedule/cancel",
                       data={"csrf_token": token}).status_code == 409

    scheduled = _make_job("scheduled")
    running = _pending()[0]["id"]
    conn = assignments.connect()
    try:
        assignments.claim(running, "2026-12-15T11:00:00Z", conn=conn, trunk_id=87)
    finally:
        conn.close()
    blocked = client.post(f"/jobs/{scheduled}/schedule/cancel",
                          data={"csrf_token": token})
    assert blocked.status_code == 409
    assert jobs.get_job(scheduled)["status"] == "scheduled"


# --- rollback ---------------------------------------------------------------

def test_uploaded_activate_page_places_discard_with_activation_actions(client):
    job_id = _make_job("uploaded")
    _login(client)

    html = client.get(f"/jobs/{job_id}/activate").text

    assert 'class="task-two-col no-side"' in html
    assert 'class="task-side-col"' not in html
    assert 'id="discard-task"' not in html
    assert "Ready To Activate" in html
    assert "Activate Now" in html and "Schedule Activation" in html
    assert "Schedule For Later" in html
    assert "Deck ID" in html and "#412" in html
    assert (f'<a class="button danger-button form-actions-danger" '
            f'href="/jobs/{job_id}/delete">Discard Task</a>') in html
    actions = html[html.index('form-actions-danger'):]
    actions = actions[:actions.index("</div>")]
    assert actions.index("Discard Task") < actions.index("Activate Now") < actions.index("Schedule Activation")


def test_scheduled_activate_page_places_discard_with_schedule_actions(client):
    job_id = _make_job("scheduled")
    jobs.update_job_fields(job_id, converted_row_count=29544)
    _login(client)

    html = client.get(f"/jobs/{job_id}/activate").text

    assert 'class="task-two-col no-side"' in html
    assert 'class="task-side-col"' not in html
    assert 'id="discard-task"' not in html
    assert "Scheduled Activation" in html and "Cancel Schedule" in html
    assert "Another Schedule Is Pending" not in html
    assert 'name="replace_existing"' not in html
    assert "New Activation Date (UTC)" in html and "New Activation Time (UTC)" in html
    assert "Cancel Schedule leaves the verified deck uploaded" in html
    assert "29,544" in html and "29544" not in html
    assert '<details class="schedule-edit-panel">' in html
    assert "Edit Schedule" in html and "Save Schedule" in html
    footer = html[html.index('<footer class="schedule-danger-footer">'):]
    assert (f'<a class="button danger-button" '
            f'href="/jobs/{job_id}/delete">Discard Task</a>') in footer
    assert "Discard Task removes the deck from the switch and deletes this task." in footer
    actions = html[html.index('<div class="schedule-current-actions">'):]
    actions = actions[:actions.index("</div>")]
    assert "Discard Task" not in actions
    assert html.index("Edit Schedule") < html.index('class="schedule-danger-footer"')


def test_scheduled_status_panel_shows_run_time_countdown_and_auto_update(client):
    job_id = _make_job("scheduled", run_at="2027-06-01T12:30:00Z")
    _login(client)

    html = client.get(f"/jobs/{job_id}/activate").text

    assert "Progress Status" in html
    assert "Activation scheduled" in html
    assert 'class="status-hero-icon"' in html
    assert "status-facts" in html
    assert "Run at" in html and "2027-06-01T12:30:00Z" in html
    assert 'data-local-utc="2027-06-01T12:30:00Z"' in html
    assert "Local time" not in html
    assert "Countdown" in html and "in " in html
    assert "Auto-updating" in html
    assert 'class="status-progress"' in html

    partial = client.get(f"/jobs/{job_id}/partial/status").text
    assert 'id="job-status"' in partial
    assert "Activation scheduled" in partial
    assert "Run at" in partial and "2027-06-01T12:30:00Z" in partial
    assert "Auto-updating" in partial


def test_scheduled_schedule_error_opens_editor_inline(client):
    job_id = _make_job("scheduled", run_at="2099-05-05T05:05:00Z")
    _login(client)
    page = client.get(f"/jobs/{job_id}").text
    response = client.post(f"/jobs/{job_id}/schedule", data={
        "csrf_token": _token(page), "activate_date": "2020-01-01",
        "activate_time": "00:00"})

    assert response.status_code == 400
    assert "at least 2 minutes" in response.text
    assert '<details class="schedule-edit-panel">' not in response.text
    assert 'value="2020-01-01"' in response.text
    assert "Save Schedule" in response.text


def test_active_activate_page_uses_full_width_and_deck_names(client):
    job_id = _make_job("active", previous_deck_id=203)
    deck_ownership.record(203, name="BTCL TNT 01/01/2027", source="test")
    _login(client)

    html = client.get(f"/jobs/{job_id}/activate").text

    assert 'class="task-two-col no-side"' in html
    assert 'id="discard-task"' not in html
    assert "Live On BTCL TNT TRUNK" in html
    assert "BTCL TNT 02/02/2027" in html
    assert "BTCL TNT 01/01/2027" in html
    assert "Previous Deck #203" not in html
    assert ">Live<" in html
    assert "Roll Back" in html


def test_rollback_panel_renders_for_active_job(client):
    job_id = _make_job("active")
    deck_ownership.record(203, name="BTCL TNT 01/01/2027", source="test")
    _login(client)

    html = client.get(f"/jobs/{job_id}/rollback").text

    assert 'id="rollback"' in html
    assert "Restore Previous Deck" in html
    assert "Current Deck" in html and "Restore To" in html
    assert "BTCL TNT 02/02/2027" in html and "BTCL TNT 01/01/2027" in html
    assert "#412" in html and "#203" in html
    assert "BTCL TNT TRUNK" in html
    assert "What Will Happen" in html and "Live Change" in html
    assert 'name="reason"' in html and 'name="confirm"' in html
    assert 'placeholder="ROLLBACK"' in html
    assert "Roll Back Reason" in html and "Type ROLLBACK To Confirm" in html
    assert "Back To Activate" in html
    assert "Recent Activity" in html and "Task Summary" in html
    assert "Last Trunk Sync" in html
    assert "View Full History" in html
    assert 'role="dialog"' not in html


def test_rollback_requires_reason_and_typed_confirmation(client):
    job_id = _make_job("active")
    _login(client)
    token = _token(client.get(f"/jobs/{job_id}").text)

    no_reason = client.post(f"/jobs/{job_id}/rollback", data={
        "csrf_token": token, "reason": "  ", "confirm": "ROLLBACK"})
    assert no_reason.status_code == 400 and "reason is required" in no_reason.text

    wrong_word = client.post(f"/jobs/{job_id}/rollback", data={
        "csrf_token": token, "reason": "bad rates", "confirm": "rollback"})
    assert wrong_word.status_code == 400 and "Type ROLLBACK" in wrong_word.text
    assert 'value="bad rates"' in wrong_word.text
    assert 'value="rollback"' in wrong_word.text
    assert "Rollback Not Submitted" in wrong_word.text
    assert wrong_word.text.index("Rollback Not Submitted") < wrong_word.text.index(
        'action="/jobs/' + str(job_id) + '/rollback"')

    assert commands.list_all() == []
    assert jobs.get_job(job_id)["status"] == "active"


def test_rollback_enqueues_exactly_one_command(client):
    job_id = _make_job("active")
    _login(client)
    token = _token(client.get(f"/jobs/{job_id}").text)
    body = {"csrf_token": token, "reason": "wrong rates", "confirm": "ROLLBACK"}

    first = client.post(f"/jobs/{job_id}/rollback", data=body)
    assert first.status_code == 303
    rows = commands.list_all()
    assert len(rows) == 1
    row = rows[0]
    assert row["kind"] == "rollback" and row["job_id"] == job_id
    assert row["status"] == commands.PENDING
    assert row["requested_by"] == "admin"
    payload = json.loads(row["payload_json"])
    assert payload == {"job_id": job_id, "reason": "wrong rates"}
    assert jobs.get_job(job_id)["status"] == "active"
    pending = client.get(f"/jobs/{job_id}/rollback").text
    assert "Rollback Requested" in pending and "Rollback requested" in pending
    assert 'action="/jobs/' + str(job_id) + '/rollback"' not in pending
    assert "View History" in pending

    pending_activate = client.get(f"/jobs/{job_id}/activate").text
    assert 'id="job-status"' in pending_activate
    assert 'id="rollback-pending"' in pending_activate
    assert "Rolling back deck" in pending_activate
    assert f'/jobs/{job_id}/partial/status?page_status=active' in pending_activate
    assert 'hx-trigger="every 5s [canPoll()]"' in pending_activate

    second = client.post(f"/jobs/{job_id}/rollback", data=body)
    assert second.status_code == 409
    assert "already requested" in second.text
    assert len(commands.list_all()) == 1


def test_rollback_unavailable_uses_friendly_status(client):
    job_id = _make_job("uploaded")
    _login(client)

    html = client.get(f"/jobs/{job_id}/rollback").text

    assert 'id="rollback-unavailable"' in html
    assert "Roll Back Unavailable" in html
    assert "This task is <strong>Awaiting schedule</strong>" in html
    assert "Open Activate" in html and "View History" in html


def test_rollback_rejects_non_active_and_missing_csrf(client):
    uploaded = _make_job("uploaded")
    _login(client)
    token = _token(client.get(f"/jobs/{uploaded}").text)

    wrong = client.post(f"/jobs/{uploaded}/rollback", data={
        "csrf_token": token, "reason": "x", "confirm": "ROLLBACK"})
    assert wrong.status_code == 409 and "cannot be rolled back" in wrong.text

    active = _make_job("active")
    assert client.post(f"/jobs/{active}/rollback", data={
        "reason": "x", "confirm": "ROLLBACK"}).status_code == 403


# --- system page commands ---------------------------------------------------

def test_system_page_lists_recent_commands(client):
    commands.enqueue("sync_trunks", requested_by="admin")
    _login(client)

    html = client.get("/settings/diagnostics").text

    assert "Recent Commands" in html
    assert "sync_trunks" in html and "pending" in html


def test_schedule_screen_lists_upcoming_and_history(client):
    scheduled = _make_job("scheduled", run_at="2099-06-01T12:30:00Z")
    uploaded = _make_job("uploaded", deck_id=413, name="BTCL TNT 03/03/2027")
    active = _make_job("active", deck_id=414, name="BTCL TNT 04/04/2027")
    _login(client)

    upcoming = client.get("/schedule").text
    assert "<h1>Schedule</h1>" in upcoming
    assert "Upcoming" in upcoming and "History" in upcoming
    assert "Awaiting schedule" in upcoming
    assert "BTCL TNT 02/02/2027" in upcoming and "BTCL TNT 03/03/2027" not in upcoming
    assert "01 Jun 2099 · 12:30" in upcoming
    assert "BTCL TNT 04/04/2027" not in upcoming
    assert f"/schedule?change_job={scheduled}" in upcoming
    assert "Change time" in upcoming
    assert f"/jobs/{uploaded}/schedule" not in upcoming

    awaiting = client.get("/schedule?tab=awaiting").text
    assert "BTCL TNT 03/03/2027" in awaiting and "Set activation" in awaiting
    assert "BTCL TNT 02/02/2027" not in awaiting

    history = client.get("/schedule?tab=history").text
    assert "BTCL TNT 04/04/2027" in history
    assert "Roll Back" in history
    assert f"/jobs/{active}/rollback" in history
    assert "BTCL TNT 02/02/2027" not in history


def test_schedule_change_modal_prefills_and_warns_about_pending(client):
    job_id = _make_job("scheduled", run_at="2099-06-01T12:30:00Z")
    _login(client)

    html = client.get(f"/schedule?change_job={job_id}").text

    assert "Change scheduled activation" in html
    assert 'id="activate_date"' in html and 'value="2099-06-01"' in html
    assert 'id="activate_time"' in html and 'value="12:30"' in html
    assert "Pending activation on this trunk" in html
    assert "Replace the existing pending activation" in html
    assert "Save schedule" in html and "Cancel" in html
