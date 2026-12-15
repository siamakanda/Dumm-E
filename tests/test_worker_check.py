"""The worker self-check: it must report what is true, never change anything."""
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import assignments
import config
import scheduler
import worker_check


def _status(**overrides):
    base = {
        "installed": True, "enabled": True, "last_run": "2026-12-08T20:00:00",
        "last_result": 0, "next_run": "2099-12-08T23:00:00",
        "interactive_only": False, "interval_minutes": 60,
    }
    base.update(overrides)
    return base


class _Portal:
    def __init__(self, fail=False):
        self.fail = fail
        self.entered = False

    def __enter__(self):
        self.entered = True
        self.login()          # mirrors Portal.__enter__, which authenticates
        return self

    def __exit__(self, *_exc):
        return False

    def login(self):
        if self.fail:
            raise RuntimeError("Login failed (401)")
        return {}


@pytest.fixture
def healthy(monkeypatch):
    monkeypatch.setattr(scheduler, "backend", lambda: "windows")
    monkeypatch.setattr(scheduler, "task_status", lambda: _status())
    monkeypatch.setattr(scheduler, "worker_health", lambda s: ("ok", "ran 1h ago"))
    monkeypatch.setattr(scheduler, "configured_interval", lambda: 60)
    return monkeypatch


def _by_name(checks):
    return {check.name: check for check in checks}


# --- verdict ----------------------------------------------------------------

def test_exit_code_is_zero_when_healthy(healthy):
    checks = worker_check.run(portal_factory=_Portal)

    assert worker_check.exit_code(checks) == 0
    assert worker_check.failures(checks) == []


def test_exit_code_is_nonzero_when_anything_fails(healthy):
    checks = worker_check.run(portal_factory=lambda: _Portal(fail=True))

    assert worker_check.exit_code(checks) == 1
    assert worker_check.failures(checks)


# --- scheduler --------------------------------------------------------------

def test_reports_the_backend_in_use(healthy):
    checks = _by_name(worker_check.run(portal_factory=_Portal))

    assert checks["Scheduler"].level == worker_check.OK
    assert "Task Scheduler" in checks["Scheduler"].detail


def test_unsupported_scheduler_is_a_failure(monkeypatch):
    monkeypatch.setattr(scheduler, "backend", lambda: "unsupported")
    monkeypatch.setattr(scheduler, "task_status", lambda: None)

    checks = _by_name(worker_check.run(portal_factory=_Portal))

    assert checks["Scheduler"].level == worker_check.FAIL
    assert "cron" in checks["Scheduler"].detail


def test_no_active_tui_or_tray_warns(healthy, monkeypatch):
    monkeypatch.setattr("session_lock.required", lambda: True)
    monkeypatch.setattr("session_lock.is_held", lambda _path: False)

    checks = _by_name(worker_check.run(portal_factory=_Portal))

    assert checks["Session"].level == worker_check.WARN
    assert "skipped" in checks["Session"].detail


def test_session_lock_is_not_required_on_a_headless_host(healthy, monkeypatch):
    monkeypatch.setattr("session_lock.required", lambda: False)

    checks = _by_name(worker_check.run(portal_factory=_Portal))

    assert checks["Session"].level == worker_check.OK
    assert "unattended" in checks["Session"].detail


def test_systemd_worker_is_checked_by_heartbeat(healthy):
    import db
    import health

    healthy.setattr(scheduler, "backend", lambda: "systemd")
    health.write_heartbeat(db.now_utc())

    checks = _by_name(worker_check.run(portal_factory=_Portal))

    assert checks["Heartbeat"].level == worker_check.OK
    assert "Next Run" not in checks


def test_a_missing_windows_launcher_is_a_failure(healthy, tmp_path):
    healthy.setattr(scheduler, "ROOT", tmp_path)

    checks = _by_name(worker_check.run(portal_factory=_Portal))

    assert checks["Launcher"].level == worker_check.FAIL
    assert "run.bat" in checks["Launcher"].detail


def test_not_installed_is_a_failure(healthy):
    healthy.setattr(scheduler, "task_status", lambda: _status(installed=False))

    checks = _by_name(worker_check.run(portal_factory=_Portal))

    assert checks["Installed"].level == worker_check.FAIL


def test_disabled_is_a_failure(healthy):
    """Registered-but-disabled is the exact case a naive 'installed' check misses."""
    healthy.setattr(scheduler, "task_status", lambda: _status(enabled=False))

    checks = _by_name(worker_check.run(portal_factory=_Portal))

    assert checks["Enabled"].level == worker_check.FAIL


def test_interactive_only_worker_warns_about_logout(healthy):
    healthy.setattr(scheduler, "task_status", lambda: _status(interactive_only=True))

    checks = _by_name(worker_check.run(portal_factory=_Portal))

    assert checks["Survives Logout"].level == worker_check.WARN


def test_unknown_linger_status_is_only_informational(healthy):
    """If we cannot tell, say so - never claim it is fine."""
    healthy.setattr(scheduler, "task_status", lambda: _status(interactive_only=None))

    checks = _by_name(worker_check.run(portal_factory=_Portal))

    assert checks["Survives Logout"].level == worker_check.INFO


def test_systemd_logout_warning_names_the_real_fix(healthy):
    healthy.setattr(scheduler, "backend", lambda: "systemd")
    healthy.setattr(scheduler, "task_status", lambda: _status(interactive_only=True))

    checks = _by_name(worker_check.run(portal_factory=_Portal))

    assert "loginctl enable-linger" in checks["Survives Logout"].detail


# --- schedule ---------------------------------------------------------------

def test_next_run_is_shown_for_a_human(healthy):
    checks = _by_name(worker_check.run(portal_factory=_Portal))

    assert checks["Next Run"].level == worker_check.OK
    assert "/" in checks["Next Run"].detail      # MM/DD/YYYY, not raw ISO


def test_missing_next_run_warns(healthy):
    healthy.setattr(scheduler, "task_status", lambda: _status(next_run=None))

    checks = _by_name(worker_check.run(portal_factory=_Portal))

    assert checks["Next Run"].level == worker_check.WARN


def test_next_run_in_the_past_warns(healthy):
    healthy.setattr(scheduler, "task_status",
                    lambda: _status(next_run="2000-01-01T00:00:00"))

    checks = _by_name(worker_check.run(portal_factory=_Portal))

    assert checks["Next Run"].level == worker_check.WARN
    assert "past" in checks["Next Run"].detail


def test_interval_mismatch_warns_and_says_reinstall(healthy):
    """A unit left on the old hourly schedule after a change is a silent no-op."""
    healthy.setattr(scheduler, "task_status", lambda: _status(interval_minutes=60))
    healthy.setattr(scheduler, "configured_interval", lambda: 15)

    checks = _by_name(worker_check.run(portal_factory=_Portal))

    assert checks["Interval"].level == worker_check.WARN
    assert "reinstall" in checks["Interval"].detail


def test_interval_match_is_ok(healthy):
    healthy.setattr(scheduler, "task_status", lambda: _status(interval_minutes=15))
    healthy.setattr(scheduler, "configured_interval", lambda: 15)

    checks = _by_name(worker_check.run(portal_factory=_Portal))

    assert checks["Interval"].level == worker_check.OK


def test_unknown_interval_is_informational(healthy):
    healthy.setattr(scheduler, "task_status", lambda: _status(interval_minutes=None))

    checks = _by_name(worker_check.run(portal_factory=_Portal))

    assert checks["Interval"].level == worker_check.INFO


# --- queue ------------------------------------------------------------------

def test_queue_is_readable(healthy):
    checks = _by_name(worker_check.run(portal_factory=_Portal))

    assert checks["Queue"].level == worker_check.OK
    assert "pending" in checks["Queue"].detail


def test_a_stuck_running_job_warns(healthy):
    job_id = assignments.schedule(deck_id=1, deck_name="D", trunk_id=1, trunk_name="T",
                                  run_at="2026-12-01T00:00:00Z")
    conn = assignments.connect()
    try:
        conn.execute("UPDATE assignments SET status='running' WHERE id=?", (job_id,))
        conn.commit()
    finally:
        conn.close()

    checks = _by_name(worker_check.run(portal_factory=_Portal))

    assert checks["Queue"].level == worker_check.WARN
    assert "stuck" in checks["Queue"].detail


def test_an_unreadable_queue_fails_the_check(healthy, monkeypatch):
    def boom():
        raise RuntimeError("database is locked")

    monkeypatch.setattr(worker_check.assignments, "list_all", boom)

    checks = _by_name(worker_check.run(portal_factory=_Portal))

    assert checks["Queue"].level == worker_check.FAIL
    assert "locked" in checks["Queue"].detail


# --- portal -----------------------------------------------------------------

def test_portal_login_success_is_ok(healthy):
    checks = _by_name(worker_check.run(portal_factory=_Portal))

    assert checks["Portal Login"].level == worker_check.OK


def test_portal_login_failure_is_a_failure(healthy):
    checks = _by_name(worker_check.run(portal_factory=lambda: _Portal(fail=True)))

    assert checks["Portal Login"].level == worker_check.FAIL
    assert "401" in checks["Portal Login"].detail


def test_portal_login_is_attempted_once(healthy):
    """Portal.__enter__ already logs in; a second login() was a redundant request."""
    calls = []

    class P:
        def __enter__(self):
            calls.append("enter")
            self.login()
            return self

        def __exit__(self, *_exc):
            return False

        def login(self):
            calls.append("login")

    worker_check.run(portal_factory=P)

    assert calls == ["enter", "login"]


def test_missing_credentials_fail_before_dialling_out(healthy, monkeypatch):
    monkeypatch.setattr(config, "USERNAME", "")
    monkeypatch.setattr(config, "PASSWORD", "")

    checks = _by_name(worker_check.run())

    assert checks["Credentials"].level == worker_check.FAIL


def test_the_self_check_never_assigns_anything(healthy):
    """Read-only means: no deck created, no job claimed, no trunk touched."""
    before = assignments.list_all()

    worker_check.run(portal_factory=_Portal)

    assert assignments.list_all() == before
