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


def test_system_info_reports_host_health_metrics():
    info = health.system_info()

    for key in ("hostname", "platform_label", "architecture", "python_version",
                "cpu_count", "load_1", "load_5", "load_15", "cpu_load_pct",
                "memory_total_bytes", "memory_available_bytes", "memory_used_bytes",
                "memory_percent", "swap_total_bytes", "swap_used_bytes", "swap_percent",
                "disk_total_bytes", "disk_used_bytes", "disk_free_bytes", "disk_used_pct",
                "uptime_seconds", "uptime_label", "data_dir"):
        assert key in info
    assert info["cpu_count"] >= 1
    assert info["hostname"]
    assert 0 <= info["memory_percent"] <= 100
    assert 0 <= info["disk_used_pct"] <= 100
    assert info["disk_total_bytes"] >= info["disk_used_bytes"] >= 0
    if pathlib.Path("/proc/meminfo").is_file():
        assert info["memory_total_bytes"] > 0
        assert info["memory_used_bytes"] + info["memory_available_bytes"] == (
            info["memory_total_bytes"])
    if pathlib.Path("/proc/uptime").is_file():
        assert info["uptime_seconds"] is not None and info["uptime_label"]


def test_format_uptime():
    assert health._format_uptime(None) is None
    assert health._format_uptime(90) == "1m 30s"
    assert health._format_uptime(3661) == "1h 1m"
    assert health._format_uptime(90061) == "1d 1h 1m"
