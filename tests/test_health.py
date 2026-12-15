"""The worker heartbeat and the system-page facts."""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import commands
import health


def test_heartbeat_roundtrip():
    health.write_heartbeat("2026-12-15T10:00:00Z")

    assert health.heartbeat() == "2026-12-15T10:00:00Z"


def test_worker_state_thresholds():
    health.write_heartbeat("2026-12-15T10:00:00Z")

    assert health.worker_state("2026-12-15T10:00:30Z")[0] == "ok"
    assert health.worker_state("2026-12-15T10:02:30Z")[0] == "warn"
    assert health.worker_state("2026-12-15T10:06:00Z")[0] == "fail"


def test_worker_state_is_fail_when_never_seen():
    level, message, age = health.worker_state("2026-12-15T10:00:00Z")

    assert level == "fail"
    assert age is None
    assert "never" in message.lower()


def test_system_info_reports_counts_and_paths():
    commands.enqueue("sync_trunks")

    info = health.system_info()

    assert info["pending_commands"] == 1
    assert info["version"]
    assert info["db_path"].endswith(".db")
    assert 0 <= info["disk_free_pct"] <= 100
