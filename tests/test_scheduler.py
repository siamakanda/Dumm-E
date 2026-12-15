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
    """No scheduler at all: posix with no systemd/timer backend available."""
    monkeypatch.setattr(scheduler.os, "name", "posix")
    monkeypatch.setattr(scheduler.systemd_timer, "available", lambda: False)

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
    assert calls[0][-1].startswith("wscript.exe ")
    assert calls[0][-1].endswith('run-hidden.vbs"')


def test_install_uses_the_chosen_interval(monkeypatch):
    """15 minutes must reach schtasks as a minute repeat, not the old hardcoded hourly."""
    monkeypatch.setattr(scheduler.os, "name", "nt")
    calls = []
    monkeypatch.setattr(scheduler, "_run", lambda args: calls.append(args) or _Result(0))

    scheduler.install(15)

    assert "/SC" in calls[0] and calls[0][calls[0].index("/SC") + 1] == "MINUTE"
    assert calls[0][calls[0].index("/MO") + 1] == "15"


def test_install_saves_the_interval_for_the_panel(monkeypatch):
    monkeypatch.setattr(scheduler.os, "name", "nt")
    monkeypatch.setattr(scheduler, "_run", lambda _args: _Result(0))
    saved = []
    monkeypatch.setattr(scheduler.state, "set_value",
                        lambda key, value: saved.append((key, value)))

    scheduler.install(30)

    assert saved == [("worker_interval", 30)]


def test_install_refuses_when_run_bat_is_missing(monkeypatch, tmp_path):
    monkeypatch.setattr(scheduler.os, "name", "nt")
    monkeypatch.setattr(scheduler, "ROOT", tmp_path)

    with pytest.raises(RuntimeError, match="run.bat"):
        scheduler.install()


def test_install_refuses_when_the_windowless_launcher_is_missing(monkeypatch, tmp_path):
    monkeypatch.setattr(scheduler.os, "name", "nt")
    (tmp_path / "run.bat").write_text("")
    monkeypatch.setattr(scheduler, "ROOT", tmp_path)

    with pytest.raises(RuntimeError, match="run-hidden.vbs"):
        scheduler.install()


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
    """No systemd and not Windows: say so, and point at cron, instead of crashing."""
    monkeypatch.setattr(scheduler.os, "name", "posix")
    monkeypatch.setattr(scheduler.systemd_timer, "available", lambda: False)

    with pytest.raises(RuntimeError, match="systemd"):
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


def test_health_accepts_a_currently_running_task(monkeypatch):
    """0x41301 means 'still running', not a failure."""
    status = fake_status(monkeypatch, LIST_OUTPUT.replace(
        "Last Result:                          0",
        "Last Result:                          267009"))

    level, message = scheduler.worker_health(status)

    assert level == "ok"
    assert "still running" in message


def test_health_flags_a_failing_last_run(monkeypatch):
    status = fake_status(monkeypatch, LIST_OUTPUT.replace(
        "Last Result:                          0",
        "Last Result:                          1"))

    level, message = scheduler.worker_health(status)

    assert level == "fail"
    assert "code 1" in message


def test_a_non_us_timestamp_is_a_locale_warning(monkeypatch):
    """schtasks is localised; an unparseable date must not look like 'never ran'."""
    status = fake_status(monkeypatch, LIST_OUTPUT.replace(
        "Last Run Time:                        12/8/2026 12:00:01 AM",
        "Last Run Time:                        08.12.2026 00:00:01"))

    level, message = scheduler.worker_health(status)

    assert status["locale_error"] is True
    assert level == "warn"
    assert "regional format" in message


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


def test_health_off_all_schedulers(monkeypatch):
    monkeypatch.setattr(scheduler.os, "name", "posix")
    monkeypatch.setattr(scheduler.systemd_timer, "available", lambda: False)

    level, message = scheduler.worker_health(None)

    assert level == "unknown"
    assert "cron" in message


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

# --- interval reporting ----------------------------------------------------

REPEAT_OUTPUT = """\
Schedule Type:                        One Time Only, Hourly
Start Time:                           12:00:00 AM
Repeat: Every:                        1 Hour(s), 0 Minute(s)
Repeat: Until: Time:                  None
Repeat: Until: Duration:              Disabled
Repeat: Stop If Still Running:        Disabled
"""


def test_repeat_every_survives_its_own_colon(monkeypatch):
    """``Repeat: Every:`` contains a colon, so a naive split truncates the key."""
    monkeypatch.setattr(scheduler.os, "name", "nt")
    monkeypatch.setattr(scheduler, "_run", lambda _a: _Result(0, stdout=REPEAT_OUTPUT))

    status = scheduler.task_status()

    assert status["interval_minutes"] == 60


def test_interval_is_read_for_minute_schedules(monkeypatch):
    monkeypatch.setattr(scheduler.os, "name", "nt")
    output = REPEAT_OUTPUT.replace("1 Hour(s), 0 Minute(s)", "0 Hour(s), 15 Minute(s)")
    monkeypatch.setattr(scheduler, "_run", lambda _a: _Result(0, stdout=output))

    assert scheduler.task_status()["interval_minutes"] == 15


def test_interval_is_none_when_schtasks_reports_nothing(monkeypatch):
    monkeypatch.setattr(scheduler.os, "name", "nt")
    monkeypatch.setattr(scheduler, "_run", lambda _a: _Result(0, stdout="TaskName: \\x\n"))

    assert scheduler.task_status()["interval_minutes"] is None


def test_not_installed_status_carries_every_key(monkeypatch):
    """Every consumer indexes these keys; a missing one crashes the status panel."""
    monkeypatch.setattr(scheduler.os, "name", "nt")
    monkeypatch.setattr(scheduler, "_run", lambda _a: _Result(1))

    status = scheduler.task_status()

    assert set(status) == {"installed", "enabled", "last_run", "last_result",
                           "next_run", "interactive_only", "interval_minutes"}


def test_configured_interval_falls_back_when_state_is_unreadable(monkeypatch):
    monkeypatch.setattr(scheduler.state, "get", lambda *_a, **_k: (_ for _ in ()).throw(OSError()))

    assert scheduler.configured_interval() == scheduler.worker_schedule.normalise(
        scheduler.config.WORKER_INTERVAL_MINUTES)


def test_save_interval_normalises_before_storing(monkeypatch):
    saved = []
    monkeypatch.setattr(scheduler, "_remember_interval", lambda m: saved.append(m))

    assert scheduler.save_interval(13) == 15
    assert saved == [15]


# --- interval CLI ----------------------------------------------------------

def test_status_prints_the_interval(monkeypatch, capsys):
    monkeypatch.setattr(scheduler, "backend", lambda: "windows")
    monkeypatch.setattr(scheduler, "task_status", lambda: {
        "installed": True, "enabled": True, "last_run": "2026-12-08T20:00:00",
        "last_result": 0, "next_run": "2026-12-08T23:00:00",
        "interactive_only": False, "interval_minutes": 15})

    assert scheduler.main(["status"]) == 0
    assert "every 15 minutes" in capsys.readouterr().out


def test_install_takes_interval_as_a_separate_argument(monkeypatch):
    called = []
    monkeypatch.setattr(scheduler, "install", lambda minutes: called.append(minutes))

    assert scheduler.main(["install", "--interval", "20"]) == 0
    assert called == [20]


def test_install_takes_interval_with_an_equals_sign(monkeypatch):
    called = []
    monkeypatch.setattr(scheduler, "install", lambda minutes: called.append(minutes))

    assert scheduler.main(["install", "--interval=30"]) == 0
    assert called == [30]


def test_interval_value_is_not_mistaken_for_the_action(monkeypatch):
    """``--interval 15`` must not treat "15" as the verb and fall through to usage."""
    called = []
    monkeypatch.setattr(scheduler, "install", lambda minutes: called.append(minutes))

    assert scheduler.main(["--interval", "15"]) == 0
    assert called == [15]


def test_remove_ignores_an_interval_flag(monkeypatch):
    called = []
    monkeypatch.setattr(scheduler, "remove", lambda: called.append(True))

    assert scheduler.main(["remove", "--interval", "15"]) == 0
    assert called == [True]


def test_unknown_action_prints_usage(capsys):
    assert scheduler.main(["sideways"]) == 2
    assert "usage" in capsys.readouterr().out


# --- result codes are explained, not printed raw ---------------------------
#
# Found in the live log: `last run failed (code -2147020576)`. The machine had rebooted, and an
# interactive-only task refuses to start when nobody is logged in. A signed integer tells a human
# nothing about that.

def _status(**overrides):
    base = {"installed": True, "enabled": True, "last_run": "2026-12-09T20:06:14",
            "last_result": 0, "next_run": "2026-12-09T21:00:00",
            "interactive_only": False, "interval_minutes": 60}
    base.update(overrides)
    return base


def test_the_refusal_code_is_explained(monkeypatch):
    monkeypatch.setattr(scheduler.os, "name", "posix")
    monkeypatch.setattr(scheduler.systemd_timer, "available", lambda: False)

    level, message = scheduler.worker_health(_status(last_result=-2147020576))

    assert level == "fail"
    assert "-2147020576" not in message
    assert "refused" in message


def test_the_refusal_explains_the_interactive_only_cause(monkeypatch):
    monkeypatch.setattr(scheduler.os, "name", "posix")
    monkeypatch.setattr(scheduler.systemd_timer, "available", lambda: False)

    _level, message = scheduler.worker_health(
        _status(last_result=-2147020576, interactive_only=True))

    assert "only runs while you are logged in" in message


def test_a_missing_command_is_explained(monkeypatch):
    monkeypatch.setattr(scheduler.os, "name", "posix")
    monkeypatch.setattr(scheduler.systemd_timer, "available", lambda: False)

    _level, message = scheduler.worker_health(_status(last_result=-2147024894))

    assert "could not find the command" in message
    assert "reinstall" in message


def test_an_unknown_code_still_names_the_number(monkeypatch):
    """Never swallow a code we do not recognise - it is the only clue available."""
    monkeypatch.setattr(scheduler.os, "name", "posix")
    monkeypatch.setattr(scheduler.systemd_timer, "available", lambda: False)

    _level, message = scheduler.worker_health(_status(last_result=-999))

    assert "-999" in message


def test_a_successful_run_is_still_ok(monkeypatch):
    monkeypatch.setattr(scheduler.os, "name", "posix")
    monkeypatch.setattr(scheduler.systemd_timer, "available", lambda: False)

    level, message = scheduler.worker_health(_status(last_result=0))

    assert level == "ok"
    assert "ran" in message


@pytest.mark.parametrize("raw,expected", [
    ("0", 0),
    ("1", 1),
    ("-2147020576", -2147020576),
    ("0x0", 0),
    ("0x41301", 267009),
    ("", None),
    ("N/A", None),
])
def test_result_code_parses_decimal_and_hex(raw, expected):
    assert scheduler._result_code(raw) == expected


@pytest.mark.parametrize("code,expected", [
    (267009, "still running"),
    (267011, "has not run yet"),
    (267014, "stopped before it finished"),
    (-2147024891, "denied access"),
])
def test_every_known_code_has_a_sentence(code, expected):
    assert expected in scheduler._result_message(code)


def test_the_refusal_sentence_mentions_login_only_when_interactive(monkeypatch):
    assert "logged in" not in scheduler._result_message(-2147020576, {"interactive_only": False})
    assert "logged in" in scheduler._result_message(-2147020576, {"interactive_only": True})
