"""Worker-side publishing of approved jobs: create, upload, verify, resume, failures."""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import assignments
import config
import db
import job_publisher
import job_runner
import jobs
import operations
import publish

GOOD_CSV = (
    "Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur,Effective Date\n"
    "1201200,0.001,0.001,12,6,2027-01-01\n"
    "1201201,0.002,0.002,12,6,2027-01-01\n"
)


class FakePortal:
    def __init__(self, *, existing=None, returned_name=None, short_by=0,
                 upload_error=None, reject_errors=0, row_count_override=None):
        self.existing = existing
        self.returned_name = returned_name
        self.short_by = short_by
        self.upload_error = upload_error
        self.reject_errors = reject_errors
        self.row_count_override = row_count_override
        self.created = []
        self.uploads = []
        self.rows = {}
        self.next_id = 501
        self.trunk = {"id": 87, "name": "BTCL TNT TRUNK", "rate_deck_id": 203}
        self.assigned = []
        self.deleted = []

    def find_deck_id(self, name):
        return self.existing

    def create_rate_deck(self, name, *, description="", lrn_billing=True, **_):
        self.created.append({"name": name, "description": description,
                             "lrn_billing": lrn_billing})
        deck_id = self.next_id
        self.next_id += 1
        self.rows[deck_id] = 0
        return {"id": deck_id, "name": self.returned_name or name,
                "reload_pushed": True}

    def upload_rate_deck(self, deck_id, path):
        self.uploads.append((deck_id, str(path)))
        if self.upload_error:
            return {"ok": False, "error": self.upload_error, "deck_id": deck_id}
        if self.reject_errors:
            return {"ok": True, "imported": 1, "errors": self.reject_errors,
                    "deck_id": deck_id}
        count = publish._count_rows(pathlib.Path(path)) or 0
        imported = max(0, count - self.short_by)
        self.rows[deck_id] = self.rows.get(deck_id, 0) + imported
        return {"ok": True, "imported": imported, "errors": 0, "deck_id": deck_id}

    def get_deck_row_count(self, deck_id):
        if self.row_count_override is not None:
            return self.row_count_override
        return self.rows.get(deck_id, 0)

    def get_deck(self, deck_id):
        return {"id": deck_id, "enabled": True, "assigned_count": 0,
                "rate_count": self.get_deck_row_count(deck_id)}

    def get_trunk(self, trunk_id):
        return dict(self.trunk)

    def assign_rate_deck(self, trunk_id, deck_id, *, inbound=False):
        self.assigned.append((trunk_id, deck_id))
        self.trunk["rate_deck_id"] = deck_id
        return {"id": trunk_id, "rate_deck_id": deck_id}

    def list_trunks(self):
        return [dict(self.trunk)]

    def delete_rate_deck(self, deck_id):
        self.deleted.append(deck_id)
        return True


def _seed(db_path=None):
    conn = db.connect(db_path)
    try:
        with conn:
            conn.execute(
                "INSERT OR IGNORE INTO carriers(id, switch_carrier_id, name)"
                " VALUES (1, '59', 'BTCL Test Carrier')")
            conn.execute(
                "INSERT OR REPLACE INTO trunks"
                " (id, carrier_id, name, active_deck_id, synced_at)"
                " VALUES (87, 1, 'BTCL TNT TRUNK', 203, '2026-12-15T10:00:00Z')")
    finally:
        conn.close()


def _approved_job(tmp_path):
    _seed()
    job_id = jobs.create_job(trunk_id=87)
    path = tmp_path / "deck.csv"
    path.write_text(GOOD_CSV, encoding="utf-8")
    jobs.add_file(job_id, role="original", path=str(path), sha256="x" * 64,
                  size_bytes=len(GOOD_CSV), original_name="deck.csv")
    job_runner.process_job(job_id)
    jobs.update_job_fields(job_id, deck_type="full",
                           requested_deck_name="BTCL TNT 2027-01-01",
                           approved_by="admin", approved_at="2026-12-15T11:00:00Z")
    jobs.transition(job_id, "approved", action="approved", actor="admin")
    return job_id


def test_happy_path_creates_uploads_and_verifies(tmp_path):
    job_id = _approved_job(tmp_path)
    portal = FakePortal()

    status = job_publisher.publish_job(portal, job_id, now="2026-12-15T12:00:00Z")

    assert status == "uploaded"
    job = jobs.get_job(job_id)
    assert job["status"] == "uploaded"
    assert job["switch_deck_id"] == 501
    assert portal.created == [{"name": "BTCL TNT 2027-01-01",
                               "description": "BTCL Test Carrier",
                               "lrn_billing": True}]
    assert len(portal.uploads) == 1 and portal.uploads[0][0] == 501
    actions = [e["action"] for e in jobs.events_for(job_id)]
    assert "deck_created" in actions and "upload_result" in actions and "uploaded" in actions
    assert pathlib.Path(config.DECK_RESPONSES).read_text(encoding="utf-8").strip()
    ops = pathlib.Path(config.OPERATIONS_LOG).read_text(encoding="utf-8")
    assert "pending" in ops and "done" in ops
    assert list(pathlib.Path(config.DIFF_CACHE_DIR).glob("rows-*.json.gz"))


def test_existing_deck_name_is_a_collision(tmp_path):
    job_id = _approved_job(tmp_path)
    portal = FakePortal(existing=99)

    status = job_publisher.publish_job(portal, job_id)

    assert status == "needs_input"
    job = jobs.get_job(job_id)
    assert "already exists" in job["failure_reason"]
    assert portal.created == [] and portal.uploads == []


def test_pending_intent_for_another_job_is_still_a_collision(tmp_path):
    job_id = _approved_job(tmp_path)
    operations.record("create_deck", "BTCL TNT 2027-01-01", status="pending",
                      request={"name": "BTCL TNT 2027-01-01", "job_id": 999})
    portal = FakePortal(existing=99)

    assert job_publisher.publish_job(portal, job_id) == "needs_input"
    assert portal.created == []


def test_returned_name_mismatch_stops_with_needs_input(tmp_path):
    job_id = _approved_job(tmp_path)
    portal = FakePortal(returned_name="WRONG DECK NAME")

    status = job_publisher.publish_job(portal, job_id)

    assert status == "needs_input"
    job = jobs.get_job(job_id)
    assert job["switch_deck_id"] == 501
    assert "WRONG DECK NAME" in job["failure_reason"]
    assert portal.uploads == []


def test_row_drop_on_upload_fails_the_job(tmp_path):
    job_id = _approved_job(tmp_path)
    portal = FakePortal(short_by=1)

    status = job_publisher.publish_job(portal, job_id)

    assert status == "failed"
    job = jobs.get_job(job_id)
    assert job["status"] == "failed"
    assert "row-count mismatch" in job["failure_reason"]
    assert len(portal.uploads) == 1


def test_upload_error_fails_the_job(tmp_path):
    job_id = _approved_job(tmp_path)
    portal = FakePortal(upload_error="network down")

    status = job_publisher.publish_job(portal, job_id)

    assert status == "failed"
    assert "network down" in jobs.get_job(job_id)["failure_reason"]


def test_rejected_rows_fail_the_job(tmp_path):
    job_id = _approved_job(tmp_path)
    portal = FakePortal(reject_errors=1)

    status = job_publisher.publish_job(portal, job_id)

    assert status == "failed"
    assert "rejected by the switch" in jobs.get_job(job_id)["failure_reason"]


def test_switch_deck_row_count_mismatch_fails(tmp_path):
    job_id = _approved_job(tmp_path)
    portal = FakePortal(row_count_override=99)

    status = job_publisher.publish_job(portal, job_id)

    assert status == "failed"
    assert "holds 99 rate(s)" in jobs.get_job(job_id)["failure_reason"]


def test_resume_from_pending_intent_skips_create_and_finished_upload(tmp_path):
    job_id = _approved_job(tmp_path)
    operations.record("create_deck", "BTCL TNT 2027-01-01", status="pending",
                      request={"name": "BTCL TNT 2027-01-01", "lrn_billing": True,
                               "job_id": job_id})
    portal = FakePortal(existing=501, row_count_override=2)

    status = job_publisher.publish_job(portal, job_id)

    assert status == "uploaded"
    assert portal.created == [] and portal.uploads == []
    assert jobs.get_job(job_id)["switch_deck_id"] == 501


def test_resume_from_pending_intent_with_empty_deck_uploads_into_it(tmp_path):
    job_id = _approved_job(tmp_path)
    operations.record("create_deck", "BTCL TNT 2027-01-01", status="pending",
                      request={"name": "BTCL TNT 2027-01-01", "lrn_billing": True,
                               "job_id": job_id})
    portal = FakePortal(existing=501)
    portal.rows[501] = 0

    status = job_publisher.publish_job(portal, job_id)

    assert status == "uploaded"
    assert portal.created == []
    assert len(portal.uploads) == 1 and portal.uploads[0][0] == 501


def test_resume_with_a_partial_deck_blocks_instead_of_duplicating_rows(tmp_path):
    job_id = _approved_job(tmp_path)
    jobs.update_job_fields(job_id, switch_deck_id=501)
    portal = FakePortal(existing=501, row_count_override=1)

    status = job_publisher.publish_job(portal, job_id)

    assert status == "needs_input"
    assert portal.created == [] and portal.uploads == []
    job = jobs.get_job(job_id)
    assert job["status"] == "needs_input"
    assert "1 rate(s)" in job["failure_reason"]
    assert "2 were expected" in job["failure_reason"]
    assert "duplicate" in job["failure_reason"]


def test_resume_from_pending_intent_with_partial_deck_blocks_the_retry(tmp_path):
    """The first upload landed one file, the retry must not re-import the other on top."""
    job_id = _approved_job(tmp_path)
    operations.record("create_deck", "BTCL TNT 2027-01-01", status="pending",
                      request={"name": "BTCL TNT 2027-01-01", "lrn_billing": True,
                               "job_id": job_id})
    portal = FakePortal(existing=501, row_count_override=1)

    status = job_publisher.publish_job(portal, job_id)

    assert status == "needs_input"
    assert portal.created == [] and portal.uploads == []


def test_resume_with_unreadable_row_count_blocks(tmp_path):
    job_id = _approved_job(tmp_path)
    jobs.update_job_fields(job_id, switch_deck_id=501)

    class NoRowCountPortal(FakePortal):
        get_deck_row_count = None
        get_deck = None

    portal = NoRowCountPortal(existing=501)

    status = job_publisher.publish_job(portal, job_id)

    assert status == "needs_input"
    assert portal.uploads == []
    assert "row count cannot be read" in jobs.get_job(job_id)["failure_reason"]


def test_immediate_activation_blanks_rows_and_activates_in_one_step(tmp_path):
    job_id = _approved_job(tmp_path)
    jobs.update_job_fields(job_id, activate_now=1)
    portal = FakePortal()

    status = job_publisher.publish_job(portal, job_id, now="2026-12-15T12:00:00Z")

    assert status == "active"
    job = jobs.get_job(job_id)
    assert job["status"] == "active"
    assert job["switch_deck_id"] == 501
    assert job["previous_deck_id"] == 203
    assert portal.trunk["rate_deck_id"] == 501
    assert portal.assigned == [(87, 501)]
    converted = next(f for f in jobs.list_files(job_id) if f["role"] == "converted")
    lines = pathlib.Path(converted["path"]).read_text(encoding="utf-8").splitlines()
    assert lines[0].endswith("effective_date")
    assert len(lines) == 3
    assert all(line.endswith(",") for line in lines[1:])
    assert "2027-01-01" not in "\n".join(lines)
    rows = [row for row in assignments.list_all() if row.get("job_id") == job_id]
    assert rows and rows[-1]["status"] == assignments.DONE
    actions = [event["action"] for event in jobs.events_for(job_id)]
    assert "activation_immediate" in actions and "activated" in actions


def test_normal_approval_keeps_effective_dates_and_does_not_activate(tmp_path):
    job_id = _approved_job(tmp_path)
    portal = FakePortal()

    status = job_publisher.publish_job(portal, job_id, now="2026-12-15T12:00:00Z")

    assert status == "uploaded"
    assert jobs.get_job(job_id)["status"] == "uploaded"
    assert portal.assigned == []
    converted = next(f for f in jobs.list_files(job_id) if f["role"] == "converted")
    assert "2027-01-01" in pathlib.Path(converted["path"]).read_text(encoding="utf-8")


def test_immediate_activation_is_blocked_if_another_schedule_is_pending(tmp_path):
    job_id = _approved_job(tmp_path)
    jobs.update_job_fields(job_id, activate_now=1)
    assignments.schedule(deck_id=999, deck_name="Other", trunk_id=87,
                         trunk_name="BTCL TNT TRUNK", run_at="2026-12-16T00:00:00Z")
    portal = FakePortal()

    status = job_publisher.publish_job(portal, job_id, now="2026-12-15T12:00:00Z")

    assert status == "uploaded"
    assert jobs.get_job(job_id)["status"] == "uploaded"
    assert portal.assigned == []
    actions = [event["action"] for event in jobs.events_for(job_id)]
    assert "activation_immediate_blocked" in actions


def test_non_approved_jobs_are_left_alone(tmp_path):
    _seed()
    job_id = jobs.create_job(status="ready_for_review", trunk_id=87)
    portal = FakePortal()

    assert job_publisher.publish_job(portal, job_id) == "ready_for_review"
    assert portal.created == [] and portal.uploads == []
