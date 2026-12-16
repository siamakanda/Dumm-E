"""Timing telemetry: recording, aggregation, CLI report and portal request timings."""
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import config
import dumm_e
import timing


class _Response:
    status_code = 200


def test_timing_records_and_summarizes(monkeypatch):
    monkeypatch.setattr(config, "TIMING_ENABLED", True)
    timing.record("work", 10, scope="job")
    timing.record("work", 30, scope="job")
    timing.record("other", 5, scope="job")

    rows = timing.summarize()
    by_name = {row["name"]: row for row in rows}

    assert rows[0]["name"] == "work"                # highest total first
    assert by_name["work"]["count"] == 2
    assert by_name["work"]["total_ms"] == 40
    assert by_name["work"]["avg_ms"] == 20
    assert by_name["work"]["max_ms"] == 30
    assert by_name["work"]["p95_ms"] == 30


def test_timing_disabled_writes_nothing(monkeypatch):
    monkeypatch.setattr(config, "TIMING_ENABLED", False)

    assert timing.record("work", 10) is None
    assert not pathlib.Path(config.TIMING_LOG).exists()


def test_timing_rotates_at_size_limit(monkeypatch):
    monkeypatch.setattr(config, "TIMING_ENABLED", True)
    monkeypatch.setattr(config, "TIMING_LOG_MAX_BYTES", 20)
    timing.record("first", 1, scope="test")
    timing.record("second", 2, scope="test")

    path = pathlib.Path(config.TIMING_LOG)
    backup = path.with_name(path.name + ".1")
    assert backup.is_file()
    current = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert [item["name"] for item in current] == ["second"]


def test_portal_requests_are_timed_by_normalized_endpoint(monkeypatch):
    monkeypatch.setattr(config, "TIMING_ENABLED", True)
    from portal import Portal
    portal = Portal()
    monkeypatch.setattr(portal.session, "request", lambda *a, **k: _Response())
    try:
        portal._request("GET", "rate-decks/123/rates")
    finally:
        portal.session.close()

    records = timing.read_records()
    assert records[-1]["scope"] == "portal"
    assert records[-1]["name"] == "GET rate-decks/{id}/rates"
    assert records[-1]["status"] == 200
    assert records[-1]["ms"] >= 0


def test_cli_timing_report(monkeypatch, capsys):
    monkeypatch.setattr(config, "TIMING_ENABLED", True)
    timing.record("operation", 12.5, scope="job")

    assert dumm_e.main(["--timing-report"]) == 0
    out = capsys.readouterr().out
    assert "OPERATION" in out and "operation" in out and "12.50" in out
    assert dumm_e._is_interactive_conversion(
        dumm_e._parse_args(["--timing-report"])) is False
