"""Install/remove the hourly Task Scheduler job (schtasks is mocked)."""
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import scheduler


class _Result:
    def __init__(self, code=0, stdout="", stderr=""):
        self.returncode = code
        self.stdout = stdout
        self.stderr = stderr


def test_installed_true(monkeypatch):
    monkeypatch.setattr(scheduler.os, "name", "nt")
    monkeypatch.setattr(scheduler, "_run", lambda _args: _Result(0))

    assert scheduler.installed() is True


def test_installed_false(monkeypatch):
    monkeypatch.setattr(scheduler.os, "name", "nt")
    monkeypatch.setattr(scheduler, "_run", lambda _args: _Result(1))

    assert scheduler.installed() is False


def test_installed_off_windows(monkeypatch):
    monkeypatch.setattr(scheduler.os, "name", "posix")

    assert scheduler.installed() is None


def test_installed_tolerates_schtasks_errors(monkeypatch):
    monkeypatch.setattr(scheduler.os, "name", "nt")

    def boom(_args):
        raise OSError("no schtasks")

    monkeypatch.setattr(scheduler, "_run", boom)

    assert scheduler.installed() is None


def test_install_registers_the_worker(monkeypatch):
    monkeypatch.setattr(scheduler.os, "name", "nt")
    calls = []

    def fake_run(args):
        calls.append(args)
        return _Result(0)

    monkeypatch.setattr(scheduler, "_run", fake_run)

    scheduler.install()

    assert calls[0][:3] == ["schtasks", "/Create", "/F"]
    assert scheduler.TASK_NAME in calls[0]
    assert calls[0][-1].endswith("run.bat\" --run-scheduled")


def test_install_failure_raises(monkeypatch):
    monkeypatch.setattr(scheduler.os, "name", "nt")
    monkeypatch.setattr(scheduler, "_run", lambda _args: _Result(1, stderr="denied"))

    with pytest.raises(RuntimeError, match="denied"):
        scheduler.install()


def test_remove_deletes_the_task(monkeypatch):
    monkeypatch.setattr(scheduler.os, "name", "nt")
    calls = []
    monkeypatch.setattr(scheduler, "_run", lambda args: calls.append(args) or _Result(0))

    scheduler.remove()

    assert calls[0][:3] == ["schtasks", "/Delete", "/F"]


def test_install_off_windows_raises(monkeypatch):
    monkeypatch.setattr(scheduler.os, "name", "posix")

    with pytest.raises(RuntimeError, match="Windows"):
        scheduler.install()
