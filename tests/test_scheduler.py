"""Linux systemd worker facade: install/remove/status and health mapping."""
import datetime as dt
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import scheduler


def _status(**overrides):
    base = {"installed": True, "enabled": True, "last_run": "2026-12-08T20:00:00",
            "last_result": 267009, "next_run": None, "interactive_only": False,
            "interval_minutes": None}
    base.update(overrides)
    return base


def test_backend_is_systemd_only(monkeypatch):
    monkeypatch.setattr(scheduler.systemd_timer, "available", lambda: True)
    assert scheduler.backend() == "systemd"

    monkeypatch.setattr(scheduler.systemd_timer, "available", lambda: False)
    assert scheduler.backend() == "unsupported"
    assert scheduler.task_status() is None
    assert scheduler.installed() is None


def test_task_status_and_installed_delegate_to_systemd(monkeypatch):
    monkeypatch.setattr(scheduler.systemd_timer, "available", lambda: True)
    monkeypatch.setattr(scheduler.systemd_timer, "task_status",
                        lambda: _status(installed=False))

    assert scheduler.installed() is False
    assert scheduler.task_status()["enabled"] is True


def test_install_and_remove_delegate_to_systemd(monkeypatch):
    calls = []
    monkeypatch.setattr(scheduler.systemd_timer, "available", lambda: True)
    monkeypatch.setattr(scheduler.systemd_timer, "install", lambda root: calls.append(("i", root)))
    monkeypatch.setattr(scheduler.systemd_timer, "remove", lambda: calls.append(("r", None)))

    scheduler.install()
    scheduler.remove()

    assert calls == [("i", scheduler.ROOT), ("r", None)]


def test_install_and_remove_require_systemd(monkeypatch):
    monkeypatch.setattr(scheduler.systemd_timer, "available", lambda: False)

    with pytest.raises(RuntimeError, match="systemd"):
        scheduler.install()
    with pytest.raises(RuntimeError, match="systemd"):
        scheduler.remove()


@pytest.mark.parametrize("status,level,needle", [
    (None, "unknown", "systemd"),
    ({"error": "cannot reach systemd"}, "fail", "cannot reach"),
    (_status(installed=False), "warn", "not installed"),
    (_status(enabled=False), "fail", "disabled"),
    (_status(interactive_only=True), "warn", "enable-linger"),
    (_status(last_run=None), "warn", "not run yet"),
    (_status(last_result=267009), "ok", "still running"),
    (_status(last_result=3), "fail", "exit 3"),
    (_status(last_result=0), "ok", "ran"),
])
def test_worker_health_maps_systemd_state(status, level, needle):
    got_level, message = scheduler.worker_health(status)

    assert got_level == level
    assert needle in message


def test_ago_is_short_and_safe():
    assert scheduler._ago(None) == "never"
    recent = (dt.datetime.now() - dt.timedelta(seconds=30)).isoformat()
    assert scheduler._ago(recent) == "just now"
    ancient = (dt.datetime.now() - dt.timedelta(days=3)).isoformat()
    assert scheduler._ago(ancient) == "3d ago"
    assert scheduler._ago("not-a-date") == "not-a-date"


def test_status_command_exits_zero_when_running(monkeypatch, capsys):
    monkeypatch.setattr(scheduler.systemd_timer, "available", lambda: True)
    monkeypatch.setattr(scheduler.systemd_timer, "task_status", lambda: _status())

    assert scheduler.main(["status"]) == 0
    assert "still running" in capsys.readouterr().out


def test_status_command_exits_one_when_unhealthy(monkeypatch):
    monkeypatch.setattr(scheduler.systemd_timer, "available", lambda: True)
    monkeypatch.setattr(scheduler.systemd_timer, "task_status",
                        lambda: _status(enabled=False))

    assert scheduler.main(["status"]) == 1


def test_install_command_and_unknown_action(monkeypatch, capsys):
    called = []
    monkeypatch.setattr(scheduler.systemd_timer, "available", lambda: True)
    monkeypatch.setattr(scheduler.systemd_timer, "install", lambda root: called.append(root))

    assert scheduler.main(["install"]) == 0
    assert called == [scheduler.ROOT]
    assert "Installed" in capsys.readouterr().out
    assert scheduler.main(["sideways"]) == 2
    assert "usage" in capsys.readouterr().out


def test_remove_command(monkeypatch):
    called = []
    monkeypatch.setattr(scheduler.systemd_timer, "available", lambda: True)
    monkeypatch.setattr(scheduler.systemd_timer, "remove", lambda: called.append(True))

    assert scheduler.main(["remove"]) == 0
    assert called == [True]
