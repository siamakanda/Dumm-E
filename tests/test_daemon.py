"""The continuous dashboard worker tick and loop."""
import pathlib
import sys
import threading
import time


sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import admin_audit
import assignments
import commands
import daemon
import directory
import health
import job_runner
import jobs
import operations
import worker_log


class FakePortal:
    def __init__(self, *, carriers=None, trunks=None):
        self.carriers = carriers or [{"id": 59, "name": "BTCL Test Carrier"}]
        self.trunks = trunks or [
            {"id": 87, "carrier_id": 59, "name": "BTCL TNT TRUNK", "rate_deck_id": 203}]
        self.deck = {"id": 412, "enabled": True, "rate_count": 10}
        self.trunk_state = {"id": 87, "name": "BTCL TNT TRUNK", "rate_deck_id": 203}
        self.assigned = []
        self.opened = False
        self.created_decks = []
        self.uploaded_rates = []
        self.deleted = []
        self._rate_counts = {}

    def delete_rate_deck(self, deck_id):
        self.deleted.append(deck_id)
        return True

    def __enter__(self):
        self.opened = True
        return self

    def __exit__(self, *_exc):
        return False

    def list_carriers(self):
        return self.carriers

    def list_trunks(self, carrier_id=None):
        return self.trunks

    def get_deck(self, deck_id):
        return self.deck

    def get_trunk(self, trunk_id):
        return dict(self.trunk_state)

    def get_trunk_active_deck_id(self, trunk_id):
        return self.trunk_state.get("rate_deck_id")

    def get_deck_rows(self, deck_id):
        return [{"prefix": "1201200", "inter_rate": "0.001", "intra_rate": "0.001",
                 "indeterminate_rate": "0.001", "connect_fee": "0",
                 "init_duration": "12", "increment": "6", "grace_time": ""}]

    def assign_rate_deck(self, trunk_id, deck_id, *, inbound=False, trunk=None):
        self.assigned.append((trunk_id, deck_id))
        self.trunk_state = {**self.trunk_state, "rate_deck_id": deck_id}
        return {"id": trunk_id, "rate_deck_id": deck_id}

    def find_deck_id(self, name):
        return None

    def create_rate_deck(self, name, *, description="", lrn_billing=True, **_):
        self.created_decks.append({"name": name, "lrn_billing": lrn_billing})
        self._rate_counts[601] = 0
        return {"id": 601, "name": name, "reload_pushed": True}

    def upload_rate_deck(self, deck_id, path):
        import csv as _csv
        with open(path, encoding="utf-8", newline="") as handle:
            count = sum(1 for _ in _csv.reader(handle)) - 1
        self.uploaded_rates.append((deck_id, str(path)))
        self._rate_counts[deck_id] = self._rate_counts.get(deck_id, 0) + count
        return {"ok": True, "imported": count, "errors": 0}

    def get_deck_row_count(self, deck_id):
        return self._rate_counts.get(deck_id, 0)


def test_idle_tick_writes_the_heartbeat_without_opening_the_portal():
    def no_portal():
        raise AssertionError("the portal must not be opened when there is no work")

    report = daemon.tick(portal_factory=no_portal, now="2026-12-15T10:00:00Z")

    assert health.heartbeat() == "2026-12-15T10:00:00Z"
    assert report["assignments"] == []
    assert report["commands"] == []


def test_tick_processes_received_jobs_and_computes_their_diff(tmp_path):
    directory.sync_trunks(FakePortal(), now="2026-12-15T10:00:00Z")
    csv_path = tmp_path / "deck.csv"
    csv_path.write_text(
        "Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur,Effective Date\n"
        "1201200,0.001,0.001,12,6,2027-01-01\n", encoding="utf-8")
    job_id = jobs.create_job(trunk_id=87)
    jobs.add_file(job_id, role="original", path=str(csv_path), sha256="x" * 64,
                  size_bytes=10, original_name="deck.csv")
    portal = FakePortal()

    report = daemon.tick(portal_factory=lambda: portal, now="2026-12-15T10:00:00Z")

    assert report["jobs"] == [{"id": job_id, "status": "ready_for_review"}]
    assert report["diffs"] == [{"id": job_id, "status": "computed"}]
    assert jobs.get_job(job_id)["status"] == "ready_for_review"
    summary = jobs.get_diff_summary(job_id)
    assert summary["active_deck_id"] == 203
    assert summary["counts"]["unchanged"] == 1


def _unavailable_summary(attempts=1, computed_at="2026-12-15T09:00:00Z"):
    return {
        "active_deck_id": None,
        "counts": {"unavailable": True, "error": "429", "prefix_count": 1,
                   "attempts": attempts},
        "avg_change_pct": None, "billing_terms_changed": 0,
        "computed_at": computed_at,
    }


def test_tick_retries_a_transiently_unavailable_diff(tmp_path):
    directory.sync_trunks(FakePortal(), now="2026-12-15T10:00:00Z")
    csv_path = tmp_path / "deck.csv"
    csv_path.write_text(
        "Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur,Effective Date\n"
        "1201200,0.001,0.001,12,6,2027-01-01\n", encoding="utf-8")
    job_id = jobs.create_job(trunk_id=87)
    jobs.add_file(job_id, role="original", path=str(csv_path), sha256="x" * 64,
                  size_bytes=10, original_name="deck.csv")
    job_runner.process_job(job_id)
    jobs.save_diff(job_id, _unavailable_summary(attempts=1,
                                                computed_at="2026-12-15T09:00:00Z"), [])
    portal = FakePortal()

    report = daemon.tick(portal_factory=lambda: portal, now="2026-12-15T10:02:00Z")

    assert report["diffs"] == [{"id": job_id, "status": "computed"}]
    assert not jobs.get_diff_summary(job_id)["counts"].get("unavailable")


def test_tick_does_not_retry_unavailable_diff_before_interval_or_after_max_attempts():
    directory.sync_trunks(FakePortal(), now="2026-12-15T10:00:00Z")
    recent = jobs.create_job(status="ready_for_review", trunk_id=87)
    jobs.save_diff(recent, _unavailable_summary(attempts=1,
                                                computed_at="2026-12-15T10:01:30Z"), [])
    exhausted = jobs.create_job(status="ready_for_review", trunk_id=87)
    jobs.save_diff(exhausted, _unavailable_summary(attempts=3,
                                                   computed_at="2026-12-15T09:00:00Z"), [])

    def no_portal():
        raise AssertionError("no diff should be retried yet")

    report = daemon.tick(portal_factory=no_portal, now="2026-12-15T10:02:00Z")

    assert report["diffs"] == []


def _received_job(tmp_path):
    directory.sync_trunks(FakePortal(), now="2026-12-15T10:00:00Z")
    csv_path = tmp_path / "deck.csv"
    csv_path.write_text(
        "Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur,Effective Date\n"
        "1201200,0.001,0.001,12,6,2027-01-01\n", encoding="utf-8")
    job_id = jobs.create_job(trunk_id=87)
    jobs.add_file(job_id, role="original", path=str(csv_path), sha256="x" * 64,
                  size_bytes=10, original_name="deck.csv")
    return job_id


def _ready_job(tmp_path):
    job_id = _received_job(tmp_path)
    job_runner.process_job(job_id)
    return job_id


def test_job_runner_reports_conversion_progress(tmp_path):
    job_id = _received_job(tmp_path)
    seen = []

    status = job_runner.process_job(job_id, progress=lambda **kw: seen.append(kw))

    assert status == "ready_for_review"
    assert {"stage": "converting", "position": 1, "total": 1} in seen
    assert {"stage": "validating", "position": 1, "total": 1} in seen


class BlockingProcessor:
    def __init__(self, gate):
        self.gate = gate

    def __call__(self, job_id, *, now, progress):
        progress(stage="converting", position=1, total=2)
        self.gate.wait(5)
        jobs.transition(job_id, "ready_for_review", action="processed", actor="system")
        return "ready_for_review"


def test_conversion_dispatcher_runs_in_background_and_reports_progress(tmp_path):
    job_id = _received_job(tmp_path)
    gate = threading.Event()
    manager = daemon.ConversionDispatcher(processor=BlockingProcessor(gate))
    try:
        started = time.monotonic()
        report = daemon.tick(
            portal_factory=lambda: (_ for _ in ()).throw(AssertionError("no portal")),
            now="2026-12-15T10:01:00Z", conversion_manager=manager)
        elapsed = time.monotonic() - started
        assert elapsed < 1.0
        assert report["jobs"] == []
        assert jobs.get_job(job_id)["status"] == "received"

        deadline = time.time() + 2
        progress = None
        while time.time() < deadline:
            progress = jobs.get_job_progress(job_id)
            if (progress and progress["state"] == "running"
                    and progress["stage"] == "converting"):
                break
            time.sleep(0.02)
        assert progress["state"] == "running"
        assert progress["stage"] == "converting"
        assert (progress["position"], progress["total"]) == (1, 2)

        # A tick while conversion is blocked must not duplicate the job.
        assert manager.submit(job_id, now="2026-12-15T10:01:10Z") is False
        daemon.tick(
            portal_factory=lambda: (_ for _ in ()).throw(AssertionError("no portal")),
            now="2026-12-15T10:01:15Z", conversion_manager=manager)

        gate.set()
        collected = []
        deadline = time.time() + 3
        while time.time() < deadline and not collected:
            next_report = daemon.tick(
                portal_factory=FakePortal,
                now="2026-12-15T10:01:30Z", conversion_manager=manager)
            collected.extend(next_report["jobs"])
            time.sleep(0.02)
        assert {"id": job_id, "status": "ready_for_review"} in collected
        assert jobs.get_job(job_id)["status"] == "ready_for_review"
        assert jobs.get_job_progress(job_id)["state"] == "ready_for_review"
    finally:
        gate.set()
        manager.close()


class BlockingPortal:
    def __init__(self, gate):
        self.gate = gate
        self.rows = [{"prefix": "1201200", "inter_rate": "0.001",
                      "intra_rate": "0.001", "indeterminate_rate": "0.001",
                      "connect_fee": "0", "init_duration": "12",
                      "increment": "6", "grace_time": ""}]

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def get_trunk_active_deck_id(self, trunk_id):
        return 7

    def get_deck_rows(self, deck_id, on_progress=None):
        if on_progress is not None:
            on_progress(1)
        self.gate.wait(5)
        return self.rows


def test_diff_dispatcher_runs_in_background_and_reports_progress(tmp_path):
    job_id = _ready_job(tmp_path)
    gate = threading.Event()
    dispatcher = daemon.DiffDispatcher(portal_factory=lambda: BlockingPortal(gate))
    try:
        assert dispatcher.submit(job_id, now="2026-12-15T10:00:00Z") is True
        assert dispatcher.submit(job_id, now="2026-12-15T10:00:00Z") is False
        deadline = time.time() + 2
        progress = None
        while time.time() < deadline:
            progress = jobs.get_diff_progress(job_id)
            if progress and progress["state"] == "running" and progress["rows"]:
                break
            time.sleep(0.02)
        assert progress["state"] == "running"
        assert progress["rows"] == 1

        gate.set()
        result = []
        deadline = time.time() + 2
        while time.time() < deadline and not result:
            result = dispatcher.drain()
            time.sleep(0.02)
        assert result == [{"id": job_id, "status": "computed"}]
        assert jobs.get_diff_progress(job_id)["state"] == "computed"
        assert jobs.get_diff_summary(job_id)["counts"]["unchanged"] == 1
    finally:
        gate.set()
        dispatcher.close()


def test_tick_with_diff_manager_returns_without_waiting(tmp_path):
    job_id = _ready_job(tmp_path)
    gate = threading.Event()
    dispatcher = daemon.DiffDispatcher(portal_factory=lambda: BlockingPortal(gate))
    try:
        started = time.monotonic()
        report = daemon.tick(
            portal_factory=lambda: (_ for _ in ()).throw(AssertionError("no sync portal")),
            now="2026-12-15T10:01:00Z", diff_manager=dispatcher)
        elapsed = time.monotonic() - started

        assert elapsed < 1.0
        assert report["diffs"] == [{"id": job_id, "status": "queued"}]
        assert jobs.get_diff_progress(job_id)["state"] in ("queued", "running")

        gate.set()
        collected = []
        deadline = time.time() + 3
        while time.time() < deadline and not collected:
            next_report = daemon.tick(
                portal_factory=lambda: (_ for _ in ()).throw(AssertionError("no sync portal")),
                now="2026-12-15T10:01:15Z", diff_manager=dispatcher)
            collected.extend(next_report["diffs"])
            time.sleep(0.02)
        assert {"id": job_id, "status": "computed"} in collected
    finally:
        gate.set()
        dispatcher.close()


class CountingPortalFactory:
    def __init__(self):
        self.calls = 0
        self.exits = 0

    def __call__(self):
        self.calls += 1
        portal = FakePortal()

        original_exit = portal.__exit__

        def counting_exit(*exc):
            self.exits += 1
            return original_exit(*exc)

        portal.__exit__ = counting_exit
        return portal


def test_portal_session_reuses_one_login_across_ticks():
    factory = CountingPortalFactory()
    session = daemon.PortalSession(portal_factory=factory)
    try:
        with session() as first:
            assert first is session._portal
        with session() as second:
            assert second is first
        assert factory.calls == 1
        assert factory.exits == 0
    finally:
        session.close()
    assert factory.exits == 1


def test_tick_uses_the_persistent_session_across_work_ticks():
    directory.sync_trunks(FakePortal(), now="2026-12-15T10:00:00Z")
    factory = CountingPortalFactory()
    session = daemon.PortalSession(portal_factory=factory)
    try:
        commands.enqueue("sync_trunks")
        daemon.tick(portal_factory=session, now="2026-12-15T10:00:10Z")
        commands.enqueue("sync_trunks")
        daemon.tick(portal_factory=session, now="2026-12-15T10:00:25Z")
        assert factory.calls == 1
    finally:
        session.close()
    assert factory.exits == 1


def test_cleanup_stale_worker_state_clears_progress_and_reclaims_commands():
    queued = jobs.create_job(status="received")
    running = jobs.create_job(status="ready_for_review")
    jobs.set_job_progress(queued, "queued", stage="queued")
    jobs.set_job_progress(running, "running", stage="converting")
    jobs.set_diff_progress(running, "running", rows=5)
    jobs.set_diff_progress(queued, "computed", rows=1)
    cmd_id = commands.enqueue("sync_trunks")
    commands.claim_next(now="2026-12-15T10:00:00Z")

    result = daemon.cleanup_stale_worker_state(now="2026-12-15T10:00:05Z")

    assert result == {"cleared_progress": 3, "reclaimed_commands": 1,
                      "pending_uploads_cleaned": 0}
    assert jobs.get_job_progress(queued) is None
    assert jobs.get_job_progress(running) is None
    assert jobs.get_diff_progress(running) is None
    assert jobs.get_diff_progress(queued)["state"] == "computed"
    command = commands.get(cmd_id)
    assert command["status"] == commands.PENDING
    assert command["started_at"] is None
    assert any(item["event"] == "worker_started" for item in worker_log.tail(5))


def test_run_forever_cleans_stale_progress_on_startup():
    class AlreadyStopped:
        def is_set(self):
            return True

        def wait(self, _seconds):
            return True

    jobs.set_job_progress(1, "running", stage="converting")
    daemon.run_forever(interval=0, stop=AlreadyStopped())
    assert jobs.get_job_progress(1) is None


def test_second_worker_refuses_to_start_while_the_lock_is_held(capsys):
    import config
    from worker_lock import WorkerLock

    class AlreadyStopped:
        def is_set(self):
            return True

        def wait(self, _seconds):
            return True

    held = WorkerLock(config.WORKER_LOCK)
    assert held.acquire() is True
    jobs.set_job_progress(1, "running", stage="converting")
    try:
        result = daemon.run_forever(interval=0, stop=AlreadyStopped())
        assert result == 2
        captured = capsys.readouterr()
        assert "already running" in (captured.out + captured.err)
        assert jobs.get_job_progress(1) is not None
    finally:
        held.release()


def test_tick_publishes_an_approved_job(tmp_path):
    import job_runner
    directory.sync_trunks(FakePortal(), now="2026-12-15T10:00:00Z")
    csv_path = tmp_path / "deck.csv"
    csv_path.write_text(
        "Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur,Effective Date\n"
        "1201200,0.001,0.001,12,6,2027-01-01\n", encoding="utf-8")
    job_id = jobs.create_job(trunk_id=87)
    jobs.add_file(job_id, role="original", path=str(csv_path), sha256="x" * 64,
                  size_bytes=10, original_name="deck.csv")
    job_runner.process_job(job_id)
    jobs.update_job_fields(job_id, deck_type="full",
                           requested_deck_name="BTCL TNT 2027-01-01",
                           approved_by="admin", approved_at="2026-12-15T11:00:00Z")
    jobs.transition(job_id, "approved", action="approved", actor="admin")
    portal = FakePortal()

    report = daemon.tick(portal_factory=lambda: portal, now="2026-12-15T12:00:00Z")

    assert report["publishes"] == [{"id": job_id, "status": "uploaded"}]
    assert jobs.get_job(job_id)["status"] == "uploaded"
    assert portal.created_decks == [{"name": "BTCL TNT 2027-01-01",
                                     "lrn_billing": True}]
    assert len(portal.uploaded_rates) == 1


def test_tick_activates_a_job_linked_to_the_assignment():
    directory.sync_trunks(FakePortal(), now="2026-12-15T10:00:00Z")
    job_id = jobs.create_job(status="scheduled", trunk_id=87)
    jobs.update_job_fields(job_id, requested_deck_name="D", switch_deck_id=412)
    assignments.schedule(job_id=job_id, deck_id=412, deck_name="D", trunk_id=87,
                         trunk_name="BTCL TNT TRUNK", run_at="2026-12-01T00:00:00Z")
    portal = FakePortal()

    report = daemon.tick(portal_factory=lambda: portal, now="2026-12-02T00:00:00Z")

    assert report["assignments"][0]["status"] == assignments.DONE
    job = jobs.get_job(job_id)
    assert job["status"] == "active"
    assert job["previous_deck_id"] == 203
    assert jobs.events_for(job_id)[-1]["action"] == "activated"


def test_rollback_command_rolls_back_a_linked_job():
    directory.sync_trunks(FakePortal(), now="2026-12-15T10:00:00Z")
    job_id = jobs.create_job(status="active", trunk_id=87)
    jobs.update_job_fields(job_id, requested_deck_name="D", switch_deck_id=412,
                           previous_deck_id=203)
    aid = assignments.schedule(job_id=job_id, deck_id=412, deck_name="D",
                               trunk_id=87, trunk_name="BTCL TNT TRUNK",
                               run_at="2026-12-01T00:00:00Z")
    conn = assignments.connect()
    try:
        assignments.set_previous_deck(aid, 203, conn=conn)
        assignments.claim(aid, "2026-12-01T00:00:00Z", conn=conn, trunk_id=87)
        assignments.finish(aid, assignments.DONE, conn=conn)
    finally:
        conn.close()
    portal = FakePortal()
    portal.trunk_state = {**portal.trunk_state, "rate_deck_id": 412}
    commands.enqueue("rollback", job_id=job_id,
                     payload={"job_id": job_id, "reason": "bad rates"},
                     requested_by="admin")

    report = daemon.tick(portal_factory=lambda: portal, now="2026-12-15T10:00:00Z")

    assert report["commands"][0]["status"] == commands.DONE
    assert jobs.get_job(job_id)["status"] == "rolled_back"
    assert portal.assigned == [(87, 203)]
    event = jobs.events_for(job_id)[-1]
    assert event["action"] == "rolled_back" and event["actor"] == "admin"


def test_tick_runs_due_assignments():
    assignments.schedule(deck_id=412, deck_name="D", trunk_id=87,
                         trunk_name="BTCL TNT TRUNK", run_at="2026-12-01T00:00:00Z")
    portal = FakePortal()

    report = daemon.tick(portal_factory=lambda: portal, now="2026-12-02T00:00:00Z")

    assert report["assignments"][0]["status"] == assignments.DONE
    assert portal.assigned == [(87, 412)]


def test_sync_trunks_command_populates_the_directory():
    cmd_id = commands.enqueue("sync_trunks")
    portal = FakePortal()

    report = daemon.tick(portal_factory=lambda: portal, now="2026-12-15T10:00:00Z")

    assert report["commands"][0]["status"] == commands.DONE
    assert commands.get(cmd_id)["status"] == commands.DONE
    trunks = directory.list_trunks()
    assert trunks[0]["id"] == 87
    assert trunks[0]["active_deck_id"] == 203
    assert trunks[0]["carrier_name"] == "BTCL Test Carrier"


def _completed_assignment(previous=203, deck=412):
    job_id = assignments.schedule(deck_id=deck, deck_name="D", trunk_id=87,
                                  trunk_name="BTCL TNT TRUNK",
                                  run_at="2026-12-01T00:00:00Z")
    conn = assignments.connect()
    try:
        assignments.set_previous_deck(job_id, previous, conn=conn)
        assignments.claim(job_id, "2026-12-01T00:00:00Z", conn=conn)
        assignments.finish(job_id, assignments.DONE, conn=conn)
    finally:
        conn.close()
    return job_id


def test_rollback_command_restores_the_previous_deck():
    assignment_id = _completed_assignment()
    cmd_id = commands.enqueue("rollback", payload={"assignment_id": assignment_id})
    portal = FakePortal()
    portal.trunk_state = {**portal.trunk_state, "rate_deck_id": 412}

    report = daemon.tick(portal_factory=lambda: portal, now="2026-12-15T10:00:00Z")

    assert report["commands"][0]["status"] == commands.DONE
    assert commands.get(cmd_id)["status"] == commands.DONE
    assert portal.assigned == [(87, 203)]
    assert assignments.get(assignment_id)["rolled_back_at"] is not None


def test_discard_task_command_deletes_owned_deck_and_local_job(tmp_path):
    directory.sync_trunks(FakePortal(), now="2026-12-15T10:00:00Z")
    job_id = jobs.create_job(status="scheduled", trunk_id=87)
    jobs.update_job_fields(job_id, switch_deck_id=412, requested_deck_name="D")
    assignment_id = assignments.schedule(
        job_id=job_id, deck_id=412, deck_name="D", trunk_id=87,
        trunk_name="BTCL TNT TRUNK", run_at="2026-12-16T00:00:00Z")
    operations.record("create_deck", "D", status="done", response={"id": 412})
    commands.enqueue("discard_task", job_id=job_id,
                     payload={"job_id": job_id, "deck_id": 412},
                     requested_by="admin")
    portal = FakePortal()

    report = daemon.tick(portal_factory=lambda: portal, now="2026-12-15T10:00:00Z")

    assert report["commands"][0]["status"] == commands.DONE
    assert jobs.get_job(job_id) is None
    assert portal.deleted == [412]
    assert assignments.get(assignment_id)["status"] == assignments.CANCELLED
    discarded = [row for row in admin_audit.records() if row["event"] == "task_discarded"]
    assert discarded and discarded[-1]["job_id"] == job_id
    assert discarded[-1]["deck_deleted"] is True


def test_discard_task_keeps_the_task_when_switch_delete_fails():
    directory.sync_trunks(FakePortal(), now="2026-12-15T10:00:00Z")
    job_id = jobs.create_job(status="uploaded", trunk_id=87)
    jobs.update_job_fields(job_id, switch_deck_id=412, requested_deck_name="D")
    operations.record("create_deck", "D", status="done", response={"id": 412})
    commands.enqueue("discard_task", job_id=job_id,
                     payload={"job_id": job_id, "deck_id": 412},
                     requested_by="admin")

    class FailingPortal(FakePortal):
        def delete_rate_deck(self, deck_id):
            return False

    report = daemon.tick(portal_factory=FailingPortal, now="2026-12-15T10:00:00Z")

    assert report["commands"][0]["status"] == commands.FAILED
    assert jobs.get_job(job_id) is not None
    assert jobs.get_job(job_id)["status"] == "uploaded"
    assert any(event["action"] == "discard_failed" for event in jobs.events_for(job_id))


def test_unknown_command_fails_without_killing_the_tick():
    cmd_id = commands.enqueue("mystery")
    portal = FakePortal()

    report = daemon.tick(portal_factory=lambda: portal, now="2026-12-15T10:00:00Z")

    assert report["commands"][0]["status"] == commands.FAILED
    assert commands.get(cmd_id)["status"] == commands.FAILED
    assert "unknown command kind" in commands.get(cmd_id)["result_json"]


def test_run_forever_survives_a_raising_tick(monkeypatch, capsys):
    calls = []

    class Stop:
        def is_set(self):
            return len(calls) >= 2

        def wait(self, _seconds):
            return self.is_set()

    def fake_tick(**_kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")
        return {"heartbeat": "x", "assignments": [], "commands": []}

    monkeypatch.setattr(daemon, "tick", fake_tick)

    assert daemon.run_forever(interval=0, stop=Stop()) == 0
    assert len(calls) == 2
    assert "boom" in capsys.readouterr().out


def test_external_healthcheck_ping_is_best_effort(monkeypatch):
    calls = []

    class Response:
        status_code = 200

    def fake_get(url, timeout=None):
        calls.append((url, timeout))
        return Response()

    monkeypatch.setattr(daemon.requests, "get", fake_get)

    assert daemon.ping_healthcheck("https://monitor.example/ping", timeout=3) is True
    assert calls == [("https://monitor.example/ping", 3)]

    def boom(_url, timeout=None):
        raise RuntimeError("network down")

    monkeypatch.setattr(daemon.requests, "get", boom)
    assert daemon.ping_healthcheck("https://monitor.example/ping") is False
    assert daemon.ping_healthcheck("") is False
