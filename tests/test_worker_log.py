"""D8: structured JSONL worker logs with job_id, tick events and system-page tail."""
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import config
import daemon
import jobs
import notify
import worker_log


def _records():
    path = pathlib.Path(config.WORKER_LOG)
    if not path.is_file():
        return []
    records = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            records.append(json.loads(line))
        except ValueError:
            continue
    return records


def test_emit_writes_jsonl_with_job_id_and_tail_reads_newest_first(tmp_path):
    worker_log.emit("job_processed", job_id=7, status="needs_input")
    worker_log.emit("tick_failed", level="error", error="boom", message="tick broke")
    path = pathlib.Path(config.WORKER_LOG)
    path.write_text(path.read_text(encoding="utf-8") + "not-json\n", encoding="utf-8")

    records = _records()
    assert records[0]["event"] == "job_processed"
    assert records[0]["job_id"] == 7
    assert records[0]["status"] == "needs_input"
    assert records[0]["ts"].endswith("Z")
    assert records[0]["level"] == "info"
    assert "job_id" not in records[1]
    assert records[1]["level"] == "error" and records[1]["message"] == "tick broke"

    recent = worker_log.tail(5)
    assert [item["event"] for item in recent] == ["tick_failed", "job_processed"]
    assert worker_log.tail(1)[0]["event"] == "tick_failed"


def test_worker_log_rotates_when_it_reaches_the_size_limit(monkeypatch):
    monkeypatch.setattr(config, "WORKER_LOG_MAX_BYTES", 40)
    worker_log.emit("first", job_id=1)
    worker_log.emit("second", job_id=2)

    path = pathlib.Path(config.WORKER_LOG)
    backup = path.with_name(path.name + ".1")
    assert backup.is_file()
    current = _records()
    assert [item["event"] for item in current] == ["second"]
    previous = [json.loads(line) for line in backup.read_text(encoding="utf-8").splitlines()]
    assert [item["event"] for item in previous] == ["first"]


def test_emit_never_raises_when_the_log_cannot_be_written(monkeypatch):
    monkeypatch.setattr(config, "WORKER_LOG", config.BACKUP_DIR)
    pathlib.Path(config.BACKUP_DIR).mkdir(parents=True, exist_ok=True)

    record = worker_log.emit("tick_failed", level="error", error="x")

    assert record["event"] == "tick_failed"


def test_tick_logs_a_processed_job_with_its_job_id(tmp_path):
    csv_path = tmp_path / "unknown.csv"
    csv_path.write_text("ColA,ColB,ColC\n1201200,0.1,0.2\n", encoding="utf-8")
    job_id = jobs.create_job()
    jobs.add_file(job_id, role="original", path=str(csv_path), sha256="x" * 64,
                  size_bytes=20, original_name="unknown.csv")

    def no_portal():
        raise AssertionError("needs_input needs no portal")

    report = daemon.tick(portal_factory=no_portal, now="2026-12-15T10:00:00Z")

    assert report["jobs"][0]["status"] == "needs_input"
    records = _records()
    assert any(item["event"] == "job_processed" and item.get("job_id") == job_id
               and item.get("status") == "needs_input" for item in records)


def test_tick_logs_a_failed_job_and_notifies(monkeypatch, tmp_path):
    job_id = jobs.create_job()
    csv_path = tmp_path / "x.csv"
    csv_path.write_text("Prefix,Inter Rate,Intra Rate\n1201200,0.1,0.2\n", encoding="utf-8")
    jobs.add_file(job_id, role="original", path=str(csv_path), sha256="x" * 64,
                  size_bytes=30, original_name="x.csv")

    def explode(_job_id, now=None):
        raise RuntimeError("processor exploded")

    monkeypatch.setattr(daemon.job_runner, "process_job", explode)
    notices = []
    monkeypatch.setattr(
        notify, "send",
        lambda event, message, **kw: notices.append((event, message, kw)) or {})

    report = daemon.tick(portal_factory=lambda: (_ for _ in ()).throw(
        AssertionError("no portal")), now="2026-12-15T10:00:00Z")

    assert report["jobs"][0]["status"] == "failed"
    assert report["jobs"][0]["error"] == "processor exploded"
    records = _records()
    failed = [item for item in records if item["event"] == "job_processed"]
    assert failed[-1]["level"] == "error" and failed[-1]["job_id"] == job_id
    assert notices[-1][0] == "job_failed" and notices[-1][2]["job_id"] == job_id


def test_run_forever_logs_tick_failures_structured(monkeypatch):
    class Stop:
        def __init__(self):
            self.calls = 0

        def is_set(self):
            return self.calls >= 1

        def wait(self, _seconds):
            self.calls += 1
            return True

    monkeypatch.setattr(daemon, "tick",
                        lambda **_kw: (_ for _ in ()).throw(RuntimeError("tick boom")))
    notices = []
    monkeypatch.setattr(
        notify, "send",
        lambda event, message, **kw: notices.append((event, message, kw)) or {})

    assert daemon.run_forever(interval=0, stop=Stop()) == 0

    records = _records()
    assert records[-1]["event"] == "tick_failed"
    assert records[-1]["level"] == "error" and records[-1]["error"] == "tick boom"
    assert notices[-1][0] == "worker_error"
