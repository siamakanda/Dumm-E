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


# --- health: is the worker actually working? --------------------------------

LIST_OUTPUT = """\
Folder: \\
HostName:                             DESKTOP-KO962QL
TaskName:                             \\Dumm-E Assignments
Next Run Time:                        12/8/2026 1:00:00 AM
Status:                               Ready
Logon Mode:                           Interactive only
Last Run Time:                        12/8/2026 12:00:01 AM
Last Result:                          0
Scheduled Task State:                 Enabled
Run As User:                          SIAM
"""


def fake_status(monkeypatch, output=LIST_OUTPUT, code=0):
    monkeypatch.setattr(scheduler.os, "name", "nt")
    monkeypatch.setattr(scheduler, "_run", lambda _args: _Result(code, stdout=output))
    return scheduler.task_status()


def test_task_status_reads_the_real_fields(monkeypatch):
    status = fake_status(monkeypatch)

    assert status["installed"] is True
    assert status["enabled"] is True
    assert status["last_result"] == 0
    assert status["last_run"].startswith("2026-12-08T00:00:01")
    assert status["next_run"].startswith("2026-12-08T01:00:00")
    assert status["interactive_only"] is True


def test_health_ok_after_a_successful_run(monkeypatch):
    status = fake_status(monkeypatch)

    level, message = scheduler.worker_health(status)

    assert level == "ok"
    assert "ran" in message


def test_health_flags_a_disabled_task(monkeypatch):
    """Registered but disabled is the exact case 'installed' cannot see."""
    status = fake_status(monkeypatch, LIST_OUTPUT.replace(
        "Scheduled Task State:                 Enabled",
        "Scheduled Task State:                 Disabled"))

    level, message = scheduler.worker_health(status)

    assert level == "fail"
    assert "disabled" in message


def test_health_flags_a_failing_last_run(monkeypatch):
    status = fake_status(monkeypatch, LIST_OUTPUT.replace(
        "Last Result:                          0",
        "Last Result:                          1"))

    level, message = scheduler.worker_health(status)

    assert level == "fail"
    assert "code 1" in message


def test_health_flags_a_task_that_never_ran(monkeypatch):
    status = fake_status(monkeypatch, LIST_OUTPUT.replace(
        "Last Run Time:                        12/8/2026 12:00:01 AM",
        "Last Run Time:                        N/A"))

    level, message = scheduler.worker_health(status)

    assert level == "warn"
    assert "not run yet" in message


def test_health_reports_not_installed(monkeypatch):
    status = fake_status(monkeypatch, code=1)

    level, message = scheduler.worker_health(status)

    assert level == "warn"
    assert "not installed" in message


def test_health_off_windows(monkeypatch):
    monkeypatch.setattr(scheduler.os, "name", "posix")

    level, message = scheduler.worker_health(None)

    assert level == "unknown"
    assert "Windows" in message


@pytest.mark.parametrize("iso,expected", [
    (None, "never"),
    ("2026-12-08T00:00:01", None),
])
def test_ago_is_short_and_safe(iso, expected):
    value = scheduler._ago(iso)
    assert expected is None or value == expected
    assert "ago" in value or value in ("never", "just now")


def test_status_command_exits_zero_when_healthy(monkeypatch, capsys):
    fake_status(monkeypatch)

    assert scheduler.main(["status"]) == 0
    assert "ran" in capsys.readouterr().out


def test_status_command_exits_one_when_unhealthy(monkeypatch):
    fake_status(monkeypatch, code=1)

    assert scheduler.main(["status"]) == 1
