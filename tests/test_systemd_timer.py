"""The Linux backend: the continuous systemd user service, and reading real state back."""
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import scheduler
import systemd_timer


class _Result:
    def __init__(self, code=0, stdout="", stderr=""):
        self.returncode = code
        self.stdout = stdout
        self.stderr = stderr


@pytest.fixture
def units(tmp_path, monkeypatch):
    """Point the unit directory at a temp path so tests never touch ~/.config."""
    monkeypatch.setattr(systemd_timer, "unit_dir", lambda: tmp_path / "systemd" / "user")
    monkeypatch.setattr(systemd_timer, "available", lambda: True)
    monkeypatch.setattr(systemd_timer, "_user_bus_error", lambda: None)
    return tmp_path / "systemd" / "user"


# --- unit contents ----------------------------------------------------------

def test_service_unit_runs_the_worker_continuously(tmp_path):
    text = systemd_timer.service_unit(tmp_path)

    assert "Type=simple" in text
    assert "Restart=on-failure" in text
    assert f"WorkingDirectory={tmp_path}" in text
    assert "dumm_e.py --worker" in text
    assert "WantedBy=default.target" in text


def test_service_unit_uses_the_current_interpreter(tmp_path):
    text = systemd_timer.service_unit(tmp_path)

    assert systemd_timer.python_exe()
    assert text.count(".py") == 1


def test_python_exe_prefers_the_project_venv(tmp_path):
    venv = tmp_path / ".venv" / "bin" / "python"
    venv.parent.mkdir(parents=True)
    venv.write_text("", encoding="utf-8")

    assert systemd_timer.python_exe(tmp_path) == str(venv)


def test_service_unit_quotes_paths_with_spaces(tmp_path):
    root = tmp_path / "with space"

    text = systemd_timer.service_unit(root)

    assert f'WorkingDirectory="{root}"' in text
    assert f'"{root / "dumm_e.py"}"' in text


def test_service_unit_writes_to_the_worker_log(tmp_path):
    text = systemd_timer.service_unit(tmp_path)

    assert "StandardOutput=append:" in text
    assert "worker.log" in text


def test_install_creates_the_logs_directory(tmp_path, units, monkeypatch):
    monkeypatch.setattr(systemd_timer, "_systemctl", lambda *a, check=True: _Result(0))

    systemd_timer.install(tmp_path)

    assert (tmp_path / "logs").is_dir()


# --- install / remove -------------------------------------------------------

def test_install_writes_and_enables_the_service_and_retires_the_old_timer(
        tmp_path, units, monkeypatch):
    units.mkdir(parents=True)
    (units / systemd_timer.LEGACY_TIMER_FILE).write_text("x", encoding="utf-8")
    (units / systemd_timer.LEGACY_SERVICE_FILE).write_text("x", encoding="utf-8")
    calls = []
    monkeypatch.setattr(systemd_timer, "_systemctl",
                        lambda *args, check=True: calls.append(args) or _Result(0))

    written = systemd_timer.install(tmp_path)

    assert (units / systemd_timer.SERVICE_FILE).is_file()
    assert not (units / systemd_timer.LEGACY_TIMER_FILE).exists()
    assert not (units / systemd_timer.LEGACY_SERVICE_FILE).exists()
    assert len(written) == 1
    assert ("daemon-reload",) in calls
    assert ("enable", "--now", systemd_timer.SERVICE_FILE) in calls


def test_install_raises_when_systemctl_fails(tmp_path, units, monkeypatch):
    def boom(*_args, check=True):
        raise RuntimeError("Failed to connect to bus")

    monkeypatch.setattr(systemd_timer, "_systemctl", boom)

    with pytest.raises(RuntimeError, match="bus"):
        systemd_timer.install(tmp_path)


def test_install_without_systemd_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(systemd_timer, "available", lambda: False)

    with pytest.raises(RuntimeError, match="systemd"):
        systemd_timer.install(tmp_path)


def test_remove_deletes_the_service_and_any_legacy_units(units, monkeypatch):
    monkeypatch.setattr(systemd_timer, "_systemctl",
                        lambda *args, check=True: _Result(0))
    units.mkdir(parents=True)
    for name in (systemd_timer.SERVICE_FILE, systemd_timer.LEGACY_SERVICE_FILE,
                 systemd_timer.LEGACY_TIMER_FILE):
        (units / name).write_text("x", encoding="utf-8")

    systemd_timer.remove()

    assert not (units / systemd_timer.SERVICE_FILE).exists()
    assert not (units / systemd_timer.LEGACY_SERVICE_FILE).exists()
    assert not (units / systemd_timer.LEGACY_TIMER_FILE).exists()


def test_remove_tolerates_units_that_were_never_installed(units, monkeypatch):
    monkeypatch.setattr(systemd_timer, "_systemctl", lambda *a, check=True: _Result(0))

    systemd_timer.remove()


# --- status ----------------------------------------------------------------

SHOW_OUTPUT = """\
UnitFileState=enabled
ActiveState=active
SubState=running
ExecMainStatus=0
ExecMainStartTimestamp=1765224000000000
"""


def fake_show(monkeypatch, output=SHOW_OUTPUT, linger="Linger=yes", code=0):
    monkeypatch.setattr(systemd_timer, "available", lambda: True)

    def run(cmd, **_kwargs):
        if cmd[0] == "loginctl":
            return _Result(0, stdout=linger + "\n")
        return _Result(code, stdout=output)

    monkeypatch.setattr(systemd_timer.subprocess, "run", run)


def test_task_status_reads_real_systemd_fields(monkeypatch, tmp_path):
    (tmp_path / systemd_timer.SERVICE_FILE).write_text("x", encoding="utf-8")
    monkeypatch.setattr(systemd_timer, "unit_dir", lambda: tmp_path)
    fake_show(monkeypatch)

    status = systemd_timer.task_status()

    assert status["enabled"] is True
    assert status["last_result"] == 267009              # running sentinel -> worker_health ok
    assert status["last_run"].startswith("2025-12-08")
    assert status["next_run"] is None
    assert scheduler.worker_health(status)[0] == "ok"


def test_task_status_reports_a_failed_service(monkeypatch, tmp_path):
    (tmp_path / systemd_timer.SERVICE_FILE).write_text("x", encoding="utf-8")
    monkeypatch.setattr(systemd_timer, "unit_dir", lambda: tmp_path)
    output = SHOW_OUTPUT.replace("ActiveState=active", "ActiveState=failed").replace(
        "SubState=running", "SubState=failed").replace("ExecMainStatus=0", "ExecMainStatus=1")
    fake_show(monkeypatch, output=output)

    status = systemd_timer.task_status()

    assert status["last_result"] == 1
    assert scheduler.worker_health(status)[0] == "fail"


def test_task_status_marks_installed_only_when_the_unit_file_exists(monkeypatch, tmp_path):
    monkeypatch.setattr(systemd_timer, "unit_dir", lambda: tmp_path)
    fake_show(monkeypatch)

    assert systemd_timer.task_status()["installed"] is False


def test_task_status_flags_a_service_that_will_die_at_logout(monkeypatch):
    fake_show(monkeypatch, linger="Linger=no")

    assert systemd_timer.task_status()["interactive_only"] is True


def test_task_status_does_not_claim_interactivity_when_it_cannot_tell(monkeypatch):
    fake_show(monkeypatch, linger="")

    assert systemd_timer.task_status()["interactive_only"] is None


def test_task_status_is_none_without_systemd(monkeypatch):
    monkeypatch.setattr(systemd_timer, "available", lambda: False)

    assert systemd_timer.task_status() is None


def test_task_status_reports_an_unreachable_user_bus(monkeypatch):
    monkeypatch.setattr(systemd_timer, "available", lambda: True)
    monkeypatch.setattr(systemd_timer, "_user_bus_error",
                        lambda: "cannot reach the systemd user session")

    status = systemd_timer.task_status()

    assert status["error"] == "cannot reach the systemd user session"
    assert scheduler.worker_health(status)[0] == "fail"


def test_install_refuses_when_the_user_bus_is_unreachable(tmp_path, units, monkeypatch):
    monkeypatch.setattr(systemd_timer, "_user_bus_error", lambda: "bus is down")

    with pytest.raises(RuntimeError, match="bus is down"):
        systemd_timer.install(tmp_path)


# --- timestamp parsing ------------------------------------------------------

def test_epoch_parses_seconds():
    assert systemd_timer._epoch("@1765224000").startswith("2025-12-08")


def test_epoch_treats_microseconds_as_microseconds():
    value = systemd_timer._epoch("@1765224000000000")

    assert value.startswith("2025-12-08")


@pytest.mark.parametrize("raw", [None, "", "n/a", "0", "@0", "garbage", "-5"])
def test_epoch_rejects_anything_that_is_not_a_real_time(raw):
    assert systemd_timer._epoch(raw) is None


def test_exit_code_reads_a_real_number():
    assert systemd_timer._exit_code("0") == 0
    assert systemd_timer._exit_code("1") == 1


@pytest.mark.parametrize("raw", [None, "", " "])
def test_exit_code_is_none_before_the_service_has_ever_run(raw):
    assert systemd_timer._exit_code(raw) is None


# --- backend selection ------------------------------------------------------

def test_backend_is_systemd_on_linux_with_systemctl(monkeypatch):
    monkeypatch.setattr(scheduler.os, "name", "posix")
    monkeypatch.setattr(scheduler.systemd_timer, "available", lambda: True)

    assert scheduler.backend() == "systemd"


def test_backend_is_windows_on_windows(monkeypatch):
    monkeypatch.setattr(scheduler.os, "name", "nt")

    assert scheduler.backend() == "windows"


def test_backend_is_unsupported_without_any_scheduler(monkeypatch):
    monkeypatch.setattr(scheduler.os, "name", "posix")
    monkeypatch.setattr(scheduler.systemd_timer, "available", lambda: False)

    assert scheduler.backend() == "unsupported"


def test_install_delegates_to_systemd_on_linux(monkeypatch):
    monkeypatch.setattr(scheduler.os, "name", "posix")
    monkeypatch.setattr(scheduler.systemd_timer, "available", lambda: True)
    monkeypatch.setattr(scheduler, "_remember_interval", lambda _m: None)
    called = []
    monkeypatch.setattr(scheduler.systemd_timer, "install",
                        lambda root: called.append(root))

    scheduler.install(15)

    assert called == [scheduler.ROOT]


def test_remove_delegates_to_systemd_on_linux(monkeypatch):
    monkeypatch.setattr(scheduler.os, "name", "posix")
    monkeypatch.setattr(scheduler.systemd_timer, "available", lambda: True)
    called = []
    monkeypatch.setattr(scheduler.systemd_timer, "remove", lambda: called.append(True))

    scheduler.remove()

    assert called == [True]


def test_health_on_a_linux_host_never_mentions_windows(monkeypatch):
    monkeypatch.setattr(scheduler.os, "name", "posix")
    monkeypatch.setattr(scheduler.systemd_timer, "available", lambda: True)

    _level, message = scheduler.worker_health(None)

    assert "Windows" not in message


def test_task_status_falls_back_to_a_system_unit(monkeypatch, tmp_path):
    monkeypatch.setattr(systemd_timer, "unit_dir", lambda: tmp_path)
    monkeypatch.setattr(systemd_timer, "available", lambda: True)
    monkeypatch.setattr(systemd_timer, "_user_bus_error", lambda: None)

    def run(cmd, **_kwargs):
        if cmd[0] == "loginctl":
            return _Result(0, stdout="Linger=no\n")
        if "--user" in cmd:
            return _Result(0, stdout="UnitFileState=\nActiveState=inactive\nSubState=dead\n")
        return _Result(0, stdout=(
            "LoadState=loaded\n" + SHOW_OUTPUT))

    monkeypatch.setattr(systemd_timer.subprocess, "run", run)

    status = systemd_timer.task_status()

    assert status["installed"] is True and status["enabled"] is True
    assert status["last_result"] == 267009
    assert status["interactive_only"] is False
    assert scheduler.worker_health(status)[0] == "ok"
