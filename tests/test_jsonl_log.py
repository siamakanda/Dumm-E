"""Shared JSONL log helper: rotation, tolerant reading and per-path locking."""
import json
import pathlib
import sys
import threading

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import jsonl_log


def test_append_and_read_with_malformed_lines(tmp_path):
    path = tmp_path / "events.jsonl"
    assert jsonl_log.append(path, {"event": "a"}) is True
    path.write_text(path.read_text(encoding="utf-8") + "not-json\n[1, 2]\n", encoding="utf-8")
    assert jsonl_log.append(path, {"event": "b"}) is True

    assert [item["event"] for item in jsonl_log.records(path)] == ["a", "b"]
    assert [item["event"] for item in jsonl_log.tail(path, 1)] == ["b"]
    assert jsonl_log.records(tmp_path / "missing.jsonl") == []


def test_rotation_keeps_multiple_segments_in_order(tmp_path):
    path = tmp_path / "events.jsonl"
    for name in ("one", "two", "three", "four"):
        jsonl_log.append(path, {"event": name}, max_bytes=10, rotations=3)

    assert path.with_name(path.name + ".3").is_file()
    assert [item["event"] for item in jsonl_log.records(path, rotations=3)] == [
        "one", "two", "three", "four"]
    assert [item["event"] for item in
            jsonl_log.records(path, rotations=3, include_rotated=False)] == ["four"]


def test_single_rotation_and_disabled_limit(tmp_path):
    path = tmp_path / "events.jsonl"
    jsonl_log.append(path, {"event": "a"}, max_bytes=10, rotations=1)
    jsonl_log.append(path, {"event": "b"}, max_bytes=10, rotations=1)
    assert path.with_name(path.name + ".1").is_file()
    assert [item["event"] for item in jsonl_log.records(path, rotations=1)] == ["a", "b"]

    unlimited = tmp_path / "unlimited.jsonl"
    for index in range(5):
        jsonl_log.append(unlimited, {"event": index, "pad": "x" * 50}, max_bytes=0)
    assert not unlimited.with_name(unlimited.name + ".1").exists()
    assert [item["event"] for item in jsonl_log.records(unlimited)] == [0, 1, 2, 3, 4]


def test_malformed_settings_fall_back(tmp_path):
    path = tmp_path / "events.jsonl"
    path.write_text(json.dumps({"event": "a"}) + "\n", encoding="utf-8")
    assert jsonl_log.int_setting("nope", 7) == 7
    assert jsonl_log.rotation_count("nope", 3) == 3
    assert jsonl_log.rotation_count(0, 3) == 1
    assert len(jsonl_log.records(path, rotations="nope")) == 1


def test_append_is_best_effort_on_unwritable_path(monkeypatch, tmp_path):
    directory = tmp_path / "adir"
    directory.mkdir()
    assert jsonl_log.append(directory, {"event": "x"}) is False


def test_concurrent_appends_do_not_interleave(tmp_path):
    path = tmp_path / "events.jsonl"

    def worker(index):
        for item in range(25):
            jsonl_log.append(path, {"worker": index, "item": item}, max_bytes=10_000)

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 100
    parsed = [json.loads(line) for line in lines]
    assert len({(item["worker"], item["item"]) for item in parsed}) == 100


def test_appended_file_stays_owner_only(tmp_path):
    path = tmp_path / "events.jsonl"
    jsonl_log.append(path, {"event": "x"})
    assert path.stat().st_mode & 0o777 == 0o600
