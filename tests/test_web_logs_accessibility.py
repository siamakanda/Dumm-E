"""D8 web: learning keep/disable prompt, reject notification, system log, accessibility."""
import pathlib
import re
import sys

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import commands
import config
import directory
import jobs
import learning
import notify
import worker_log
from webapp import security
from webapp.app import create_app

PASSWORD_HASH = security.hash_password("s3cret")
TOKEN_RE = re.compile(r'name="csrf_token" value="([^"]+)"')
MAP = {"prefix": "ColA", "inter_rate": "ColB", "intra_rate": "ColC"}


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


def _seed():
    directory.sync_trunks(_DirPortal(), now="2026-12-15T10:00:00Z")


def _login(client) -> None:
    page = client.get("/login")
    response = client.post("/login", data={
        "username": "admin", "password": "s3cret", "csrf_token": _token(page.text)})
    assert response.status_code == 303


def _learned_rows(job_id):
    profile_id = learning.save_profile(
        carrier_id=1, headers=["ColA", "ColB", "ColC"], column_map=MAP,
        confirmed_by="admin", source_job_id=job_id)
    alias_id = learning.save_alias(
        alias="Alias", trunk_id=87, carrier_id=1, confirmed_by="admin",
        source_job_id=job_id)
    return profile_id, alias_id


def test_rejected_job_prompts_keep_or_disable_learned_rows(client):
    _seed()
    job_id = jobs.create_job(status="ready_for_review", trunk_id=87)
    profile_id, alias_id = _learned_rows(job_id)
    jobs.transition(job_id, "failed", action="rejected", actor="admin",
                    failure_reason="Rejected: bad rates")
    _login(client)

    page = client.get(f"/jobs/{job_id}")
    assert page.status_code == 200
    html = page.text
    assert "Learned mapping review" in html
    assert "review needed" in html
    assert f"/learning/profile/{profile_id}/keep" in html
    assert f"/learning/profile/{profile_id}/toggle" in html
    assert f"/learning/alias/{alias_id}/keep" in html
    assert f'name="next" value="/jobs/{job_id}"' in html
    assert "Keep" in html and "Disable" in html

    token = _token(html)
    kept = client.post(f"/learning/profile/{profile_id}/keep",
                       data={"csrf_token": token, "next": f"/jobs/{job_id}"})
    assert kept.status_code == 303
    assert kept.headers["location"] == f"/jobs/{job_id}"
    profile = learning.get_profile(profile_id)
    assert profile["reviewed_by"] == "admin" and profile["reviewed_at"]
    assert {p["id"]: p for p in learning.list_profiles()}[profile_id]["review_needed"] is False

    after = client.get(f"/jobs/{job_id}").text
    assert "kept by admin" in after
    # only the alias is still flagged now
    assert after.count("review needed") == 1

    kept_alias = client.post(f"/learning/alias/{alias_id}/keep",
                             data={"csrf_token": token, "next": "//evil.example"})
    assert kept_alias.status_code == 303
    assert kept_alias.headers["location"] == "/learning"
    assert learning.get_alias(alias_id)["reviewed_by"] == "admin"

    disabled = client.post(
        f"/learning/profile/{profile_id}/toggle",
        data={"csrf_token": token, "next": f"/jobs/{job_id}"})
    assert disabled.status_code == 303
    assert disabled.headers["location"] == f"/jobs/{job_id}"
    assert learning.get_profile(profile_id)["active"] == 0
    assert f"/learning/profile/{profile_id}" not in client.get(
        f"/jobs/{job_id}").text

    assert client.post("/learning/profile/99999/keep",
                       data={"csrf_token": token}).status_code == 404
    assert client.post(f"/learning/profile/{profile_id}/keep").status_code == 403


def test_rolled_back_job_also_prompts_review(client):
    _seed()
    job_id = jobs.create_job(status="active", trunk_id=87)
    profile_id, _ = _learned_rows(job_id)
    jobs.transition(job_id, "rolled_back", action="rolled_back", actor="admin",
                    details={"reason": "wrong rates"})
    _login(client)

    html = client.get(f"/jobs/{job_id}").text

    assert "Learned mapping review" in html
    assert f"/learning/profile/{profile_id}/keep" in html
    assert "rolled back" in html


def test_reject_route_notifies(client, monkeypatch):
    """The route sends the job_rejected notification; channel none keeps it offline."""
    calls = []
    monkeypatch.setattr(
        notify, "send",
        lambda event, message, **kw: calls.append((event, message, kw)) or {"sent": True})
    _seed()
    job_id = jobs.create_job(status="ready_for_review", trunk_id=87)
    _login(client)
    token = _token(client.get(f"/jobs/{job_id}").text)

    response = client.post(f"/jobs/{job_id}/reject",
                           data={"csrf_token": token, "reason": "bad rates"})

    assert response.status_code == 303
    assert calls[-1][0] == "job_rejected"
    assert calls[-1][2]["job_id"] == job_id
    assert calls[-1][2]["deliver_now"] is False
    assert "bad rates" in calls[-1][1]


def test_system_page_shows_timing_summary(client, monkeypatch):
    monkeypatch.setattr(config, "TIMING_ENABLED", True)
    import timing
    timing.record("operation", 12.5, scope="job")
    _login(client)

    html = client.get("/settings/diagnostics").text

    assert "Timing Summary" in html
    assert "operation" in html
    assert "12.5" in html


def test_system_page_shows_recent_structured_worker_events(client):
    worker_log.emit("job_processed", job_id=42, status="ready_for_review")
    worker_log.emit("tick_failed", level="error", error="boom")
    _login(client)

    page = client.get("/settings/diagnostics")

    assert page.status_code == 200
    html = page.text
    assert "Recent Worker Events" in html
    assert "job_processed" in html and "tick_failed" in html
    assert "/jobs/42" in html and "boom" in html


def test_skip_link_nav_state_color_scheme_and_responsive_css(client):
    login_page = client.get("/login").text
    assert 'class="skip-link" href="#main-content"' in login_page
    assert 'id="main-content"' in login_page
    _login(client)

    system_html = client.get("/settings").text
    assert 'class="skip-link" href="#main-content"' in system_html
    assert 'meta name="color-scheme" content="light dark"' in system_html
    assert 'href="/settings" aria-current="page"' in system_html

    dashboard_html = client.get("/dashboard").text
    assert 'href="/dashboard" aria-current="page"' in dashboard_html

    root = pathlib.Path(__file__).parent.parent
    css_dir = root / "webapp/static/css"
    css = "\n".join(path.read_text(encoding="utf-8") for path in sorted(css_dir.glob("*.css")))
    assert ".skip-link" in css
    assert "select:focus-visible" in css
    assert "@media (max-width: 640px)" in css
    assert "prefers-reduced-motion" in css
    js = (root / "webapp/static/app.js").read_text(encoding="utf-8")
    assert "htmx:afterSwap" in js and "htmx:afterRequest" in js
    assert 'form.dataset.submitting === "1"' in js
    assert "Working..." in js and "pageshow" in js and "focusAlert" in js
    assert "startProgress" in js and "stopProgress" in js and "isBackgroundPoll" in js
    assert "canPoll" in js and "data-dirty" in js and "document.hidden" in js
    assert "data-quiet-request" in js and "isEditableElement" in js
    assert "taskContentChanged" in js and "window.location.reload" in js
    assert ".notice" in css and 'button:disabled' in css
    assert ".top-progress" in css and ".dot-spin" in css and "progress" in css


def test_system_page_puts_timing_summary_last(client, monkeypatch):
    monkeypatch.setattr(config, "TIMING_ENABLED", True)
    import timing
    timing.record("operation", 12.5, scope="job")
    worker_log.emit("job_processed", job_id=42, status="ready_for_review")
    _login(client)

    html = client.get("/settings/diagnostics").text

    assert html.index("<h2>Worker</h2>") < html.index("<h2>Runtime</h2>")
    assert html.index("<h2>Recent Worker Events</h2>") < html.index(
        "<h2>Timing Summary</h2>")


def test_settings_overview_glance_and_failed_sync_details(client):
    _seed()
    command_id = commands.enqueue("sync_trunks", requested_by="admin")
    commands.finish(command_id, commands.FAILED, result={"error": "portal timeout"})
    _login(client)

    html = client.get("/settings").text

    assert "At A Glance" in html
    assert html.count('class="diagnostic-tile glance-tile"') == 4
    for label in ("Worker", "Portal API", "Backup", "Notifications"):
        assert label in html
    assert "Last Sync Failed" in html and "portal timeout" in html
    assert "Sync Trunks" in html
    assert "Switch portal is connected" not in html


def test_settings_overview_pending_sync_disables_sync_action(client):
    _seed()
    commands.enqueue("sync_trunks", requested_by="admin")
    _login(client)

    html = client.get("/settings").text

    assert "Sync Pending" in html
    assert "Syncing…" in html
    assert 'action="/trunks/sync"' in html


def test_learning_page_marks_aliases_informational(client):
    _seed()
    _login(client)

    html = client.get("/learning").text

    assert "Aliases are informational" in html
    assert "do not auto-assign trunks" in html


def test_system_page_has_no_inline_script_or_style(client):
    worker_log.emit("job_processed", job_id=1, status="needs_input")
    _login(client)

    html = client.get("/settings/diagnostics").text

    assert not re.search(r"<script(?![^>]*\bsrc=)", html)
    assert not re.search(r"\sstyle=", html)


def test_settings_pages_show_portal_mappings_and_diagnostics(client):
    _seed()
    _login(client)

    overview = client.get("/settings").text
    diagnostics = client.get("/settings/diagnostics").text
    learning = client.get("/learning").text

    assert "<h1>Settings</h1>" in overview
    assert "Portal &amp; Trunks" in overview
    assert "System Health" in overview
    assert "Portal API Health" in overview
    assert 'action="/trunks/sync"' in overview
    assert 'href="/trunks"' in overview
    assert "Remembered Mappings" not in overview
    assert "System &amp; Diagnostics" in diagnostics
    assert "Remembered Mappings" in learning
