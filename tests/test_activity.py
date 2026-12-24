"""Background activity pill + loading/progress markup."""
import pathlib
import re
import sys

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import commands
import config
import db
import health
import jobs
from webapp import security
from webapp.app import create_app

PASSWORD_HASH = security.hash_password("s3cret")
TOKEN_RE = re.compile(r'name="csrf_token" value="([^"]+)"')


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
    assert match
    return match.group(1)


def _login(client) -> None:
    page = client.get("/login")
    response = client.post("/login", data={
        "username": "admin", "password": "s3cret", "csrf_token": _token(page.text)})
    assert response.status_code == 303


def test_background_activity_reports_conversion_diff_and_command():
    first = jobs.create_job(status="received")
    second = jobs.create_job(status="ready_for_review")
    jobs.set_job_progress(first, "running", stage="converting", position=1, total=2)
    jobs.set_diff_progress(second, "running", rows=500)
    commands.enqueue("sync_trunks")
    commands.claim_next(now=db.now_utc())
    health.write_heartbeat(db.now_utc())

    activity = health.background_activity()

    assert activity["busy"] is True and activity["level"] == "busy"
    assert f"Converting job #{first} (1/2)" in activity["label"]
    assert f"Computing diff for job #{second} (500 rows)" in activity["label"]
    assert "Command sync_trunks (running)" in activity["label"]


def test_background_activity_reports_received_approved_and_idle():
    health.write_heartbeat(db.now_utc())
    assert health.background_activity()["label"] == "Worker idle"

    received = jobs.create_job(status="received")
    assert "Processing 1 received job(s)" in health.background_activity()["label"]

    jobs.transition(received, "needs_input", action="needs_input")
    approved = jobs.create_job(status="approved")
    assert "Publishing 1 approved job(s)" in health.background_activity()["label"]
    assert approved


def test_background_activity_reports_worker_down():
    health.write_heartbeat("2020-01-01T00:00:00Z")

    activity = health.background_activity()

    assert activity["level"] == "fail" and activity["label"] == "Worker down"
    assert activity["worker_level"] == "fail"


def test_activity_partial_requires_auth_and_renders_polling_fragment(app):
    anon = TestClient(app, follow_redirects=False)
    assert anon.get("/partial/activity").status_code == 303

    client = TestClient(app, follow_redirects=False)
    _login(client)
    job_id = jobs.create_job(status="received")
    jobs.set_job_progress(job_id, "running", stage="converting", position=1, total=2)
    health.write_heartbeat(db.now_utc())

    response = client.get("/partial/activity")

    assert response.status_code == 200
    assert "<html" not in response.text
    assert 'id="worker-activity"' in response.text
    assert 'data-bg-poll="true"' in response.text
    assert 'hx-trigger="every 5s [canPoll()]"' in response.text
    assert f"Converting job #{job_id} (1/2)" in response.text
    assert "dot-spin" in response.text


def test_pages_include_loading_bar_and_job_progress(client):
    _login(client)
    system = client.get("/settings").text
    assert 'id="top-progress"' in system and 'id="global-status"' in system
    assert 'id="worker-activity"' in system
    assert 'hx-trigger="every 5s [canPoll()]"' in system
    root = pathlib.Path(__file__).parent.parent
    mapping = (root / "webapp/templates/jobs/mapping.html").read_text(encoding="utf-8")
    schedule_form = (root / "webapp/templates/jobs/_schedule_form.html").read_text(
        encoding="utf-8")
    assert 'data-quiet-request="true"' in mapping
    assert 'data-quiet-request="true"' in schedule_form

    job_id = jobs.create_job(status="received")
    jobs.set_job_progress(job_id, "running", stage="converting", position=1, total=2)
    page = client.get(f"/jobs/{job_id}").text
    assert "<progress" in page and "no need to resubmit" in page
    assert 'data-bg-poll="true"' in page
