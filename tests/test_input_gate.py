"""Input-first processing gate and dedicated task-page regressions."""
import hashlib
import pathlib
import re
import sys

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import config
import daemon
import directory
import diff_runner
import job_runner
import jobs
from webapp import security
from webapp.app import create_app

PASSWORD_HASH = security.hash_password("s3cret")
TOKEN_RE = re.compile(r'name="csrf_token" value="([^"]+)"')
CSV = (
    "Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur,Effective Date\n"
    "1201200,0.001,0.001,12,6,2027-01-01\n"
    "1201201,0.002,0.002,12,6,2027-01-01\n"
)
WARN_CSV = (
    "Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur,Effective Date\n"
    "555,0.001,0.001,12,6,2027-01-01\n"
)


class _DirPortal:
    def list_carriers(self):
        return [{"id": 59, "name": "BTCL Test Carrier"}]

    def list_trunks(self):
        return [{"id": 87, "carrier_id": 59, "name": "BTCL TNT TRUNK",
                 "rate_deck_id": 203}]


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setattr(config, "WEB_USERNAME", "admin")
    monkeypatch.setattr(config, "WEB_PASSWORD_HASH", PASSWORD_HASH)
    monkeypatch.setattr(config, "WEB_SECRET_KEY", "test-secret-key")
    monkeypatch.setattr(config, "WEB_COOKIE_SECURE", False)
    monkeypatch.setattr(security, "login_throttle", security.LoginThrottle())
    return create_app()


@pytest.fixture
def client(app):
    return TestClient(app, follow_redirects=False)


def _token(html: str) -> str:
    match = TOKEN_RE.search(html)
    assert match
    return match.group(1)


def _login(client) -> None:
    page = client.get("/login")
    response = client.post("/login", data={
        "username": "admin", "password": "s3cret", "csrf_token": _token(page.text)})
    assert response.status_code == 303


def _ready_job(tmp_path, *, csv_text=CSV, compute_diff=True):
    directory.sync_trunks(_DirPortal(), now="2026-12-15T10:00:00Z")
    job_id = jobs.create_job(status="received", trunk_id=87)
    path = tmp_path / "deck.csv"
    path.write_text(csv_text, encoding="utf-8")
    jobs.add_file(job_id, role="original", path=str(path),
                  sha256=hashlib.sha256(csv_text.encode()).hexdigest(),
                  size_bytes=len(csv_text), original_name="deck.csv")
    status = job_runner.process_job(job_id)
    assert status == "ready_for_review"
    jobs.update_job_fields(job_id, billing_cycle_confirmed=1)
    if compute_diff:
        jobs.save_diff(job_id, {
            "active_deck_id": 203,
            "counts": {"prefix_count": 2, "active_prefix_count": 2, "new": 0,
                       "removed": 0, "increase": 0, "decrease": 0, "unchanged": 2},
            "avg_change_pct": None, "billing_terms_changed": 0,
            "computed_at": "2026-12-15T12:00:00Z"}, [])
    return job_id


def test_upload_collects_inputs_and_creates_draft(client):
    _login(client)
    directory.sync_trunks(_DirPortal(), now="2026-12-15T10:00:00Z")
    token = _token(client.get("/upload").text)
    response = client.post("/upload", data={
        "csrf_token": token, "trunk_id": "87",
        "effective_date": "2026-12-16", "billing_cycle": "12/6",
        "confirm_billing_cycle": "1",
    }, files={"files": ("deck.csv", CSV.encode(), "text/csv")})
    assert response.status_code == 303
    assert response.headers["location"].endswith("?notice=inputs_collected")
    job_id = int(response.headers["location"].split("?")[0].rsplit("/", 1)[1])
    job = jobs.get_job(job_id)
    assert job["status"] == "draft"
    assert job["effective_date"] == "2026-12-16"
    assert job["billing_cycle"] == "12/6"
    assert job["billing_cycle_confirmed"] == 1
    assert jobs.list_files(job_id)[0]["original_name"] == "deck.csv"

    # The worker ignores draft jobs; no conversion starts.
    def no_portal():
        raise AssertionError("portal should not be used")

    daemon.tick(portal_factory=no_portal)
    assert jobs.get_job(job_id)["status"] == "draft"
    assert not [f for f in jobs.list_files(job_id) if f["role"] == "converted"]

    process_token = _token(client.get(f"/jobs/{job_id}").text)
    started = client.post(f"/jobs/{job_id}/process",
                          data={"csrf_token": process_token})
    assert started.status_code == 303
    assert started.headers["location"].endswith("?notice=processing_started")
    assert jobs.get_job(job_id)["status"] == "received"
    assert job_runner.process_job(job_id) == "ready_for_review"
    converted = [f for f in jobs.list_files(job_id) if f["role"] == "converted"]
    assert len(converted) == 1
    assert not jobs.reprocess_needed(jobs.get_job(job_id), jobs.list_files(job_id))
    assert job_runner.process_job(job_id) == "ready_for_review"
    assert len([f for f in jobs.list_files(job_id) if f["role"] == "converted"]) == 1


def test_upload_preserves_invalid_date_and_cycle(client):
    _login(client)
    directory.sync_trunks(_DirPortal(), now="2026-12-15T10:00:00Z")
    token = _token(client.get("/upload").text)
    response = client.post("/upload", data={
        "csrf_token": token, "trunk_id": "87",
        "effective_date": "not-a-date", "billing_cycle": "bad",
    }, files={"files": ("deck.csv", CSV.encode(), "text/csv")})
    assert response.status_code == 400
    assert 'value="not-a-date"' in response.text
    assert 'value="bad"' in response.text
    assert jobs.list_jobs() == []


def test_process_button_transitions_once_and_saves_do_not_requeue(client, tmp_path):
    job_id = _ready_job(tmp_path)
    _login(client)
    assert jobs.get_job(job_id)["status"] == "ready_for_review"
    token = _token(client.get(f"/jobs/{job_id}/understood").text)

    changed = client.post(f"/jobs/{job_id}/understood", data={
        "csrf_token": token, "trunk_id": "87", "effective_date": "2027-02-02",
        "billing_cycle": "12/6", "confirm_billing_cycle": "1"})
    assert changed.status_code == 303
    assert changed.headers["location"].endswith("?notice=inputs_changed")
    job = jobs.get_job(job_id)
    assert job["status"] == "ready_for_review"
    assert job["effective_date"] == "2027-02-02"
    assert jobs.get_diff_summary(job_id) is not None
    assert jobs.reprocess_needed(job, jobs.list_files(job_id))

    page = client.get(f"/jobs/{job_id}/review").text
    assert "Inputs changed since processing" in page
    assert 'name="deck_type"' not in page
    blocked = client.post(f"/jobs/{job_id}/approve", data={
        "csrf_token": token, "deck_type": "full"})
    assert blocked.status_code == 400
    assert "Reprocess deck" in blocked.text
    assert jobs.get_job(job_id)["status"] == "ready_for_review"

    process_token = _token(client.get(f"/jobs/{job_id}/understood").text)
    processed = client.post(f"/jobs/{job_id}/process",
                            data={"csrf_token": process_token})
    assert processed.status_code == 303
    assert processed.headers["location"].endswith("?notice=reprocess_started")
    assert jobs.get_job(job_id)["status"] == "received"

    again = client.post(f"/jobs/{job_id}/process",
                        data={"csrf_token": process_token})
    assert again.status_code == 409
    assert jobs.get_job(job_id)["status"] == "received"


def test_saving_mapping_does_not_requeue(client, tmp_path):
    job_id = _ready_job(tmp_path, compute_diff=False)
    _login(client)
    token = _token(client.get(f"/jobs/{job_id}/mapping").text)
    response = client.post(f"/jobs/{job_id}/mapping", data={
        "csrf_token": token, "map_prefix": "Prefix",
        "map_inter_rate": "Inter Rate", "map_intra_rate": "Intra Rate"})
    assert response.status_code == 303
    actual = jobs.get_job(job_id)
    assert actual["status"] == "ready_for_review"
    assert jobs.reprocess_needed(actual, jobs.list_files(job_id))


def _draft_with_file(tmp_path, name="draft.csv"):
    directory.sync_trunks(_DirPortal(), now="2026-12-15T10:00:00Z")
    job_id = jobs.create_job(status="draft", trunk_id=87)
    path = pathlib.Path(config.ARCHIVE_DIR) / "2026" / "12" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(CSV, encoding="utf-8")
    jobs.add_file(job_id, role="original", path=str(path),
                  sha256=hashlib.sha256(CSV.encode()).hexdigest(),
                  size_bytes=len(CSV), original_name=name)
    return job_id, path


def test_discard_draft_deletes_job_and_files_and_requires_confirmation(client, tmp_path):
    job_id, path = _draft_with_file(tmp_path)
    _login(client)
    token = _token(client.get(f"/jobs/{job_id}/understood").text)

    missing_confirm = client.post(f"/jobs/{job_id}/discard",
                                  data={"csrf_token": token})
    assert missing_confirm.status_code == 400
    assert "Tick the confirmation box" in missing_confirm.text
    assert jobs.get_job(job_id) is not None

    discarded = client.post(f"/jobs/{job_id}/discard",
                            data={"csrf_token": token, "confirm_discard": "1"})
    assert discarded.status_code == 303
    assert discarded.headers["location"] == "/queue?notice=draft_discarded"
    assert jobs.get_job(job_id) is None
    assert not path.exists()
    page = client.get("/queue?notice=draft_discarded").text
    assert "Draft discarded." in page


def test_discard_draft_keeps_a_file_shared_with_another_job(client, tmp_path):
    first, path = _draft_with_file(tmp_path)
    second = jobs.create_job(status="draft", trunk_id=87)
    jobs.add_file(second, role="original", path=str(path), sha256="x" * 64,
                  size_bytes=len(CSV), original_name="draft.csv")
    _login(client)
    token = _token(client.get(f"/jobs/{first}/understood").text)
    response = client.post(f"/jobs/{first}/discard",
                           data={"csrf_token": token, "confirm_discard": "1"})
    assert response.status_code == 303
    assert path.exists()
    assert jobs.list_files(second)


def test_discard_rejects_non_draft_and_requires_csrf(client, tmp_path):
    job_id = _ready_job(tmp_path)
    _login(client)
    token = _token(client.get(f"/jobs/{job_id}/understood").text)
    assert client.post(f"/jobs/{job_id}/discard",
                       data={"confirm_discard": "1"}).status_code == 403
    blocked = client.post(f"/jobs/{job_id}/discard",
                          data={"csrf_token": token, "confirm_discard": "1"})
    assert blocked.status_code == 409
    assert "cannot be discarded" in blocked.text


def test_dashboard_upload_accepts_zip_and_converts(client, tmp_path):
    import io
    import zipfile
    _login(client)
    directory.sync_trunks(_DirPortal(), now="2026-12-15T10:00:00Z")
    token = _token(client.get("/upload").text)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("deck.csv", CSV)
    response = client.post("/upload", data={
        "csrf_token": token, "trunk_id": "87",
    }, files={"files": ("deck.zip", buffer.getvalue(), "application/zip")})
    assert response.status_code == 303
    job_id = int(response.headers["location"].split("?", 1)[0].rsplit("/", 1)[1])
    assert jobs.get_job(job_id)["status"] == "draft"
    process_token = _token(client.get(f"/jobs/{job_id}").text)
    assert client.post(f"/jobs/{job_id}/process",
                       data={"csrf_token": process_token}).status_code == 303
    assert job_runner.process_job(job_id) == "ready_for_review"


def _one_row_csv(prefix):
    return ("Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur,Effective Date\n"
            f"{prefix},0.001,0.001,12,6,2027-01-01\n")


def _zip_payload(entries):
    import io
    import zipfile
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
    return buffer.getvalue()


def test_zip_extracts_nested_files_and_merges(client):
    _login(client)
    directory.sync_trunks(_DirPortal(), now="2026-12-15T10:00:00Z")
    token = _token(client.get("/upload").text)
    first_zip = _zip_payload({
        "rates/a/north.csv": _one_row_csv("1201200"),
        "rates/b/south.csv": _one_row_csv("1201201"),
        "readme.txt": "ignore me",
        "__MACOSX/__MACOSX/a.csv": _one_row_csv("999"),
    })
    second_zip = _zip_payload({"sub/dir/east.csv": _one_row_csv("1201202")})
    response = client.post("/upload", data={
        "csrf_token": token, "trunk_id": "87",
        "effective_date": "2027-01-01", "billing_cycle": "12/6",
        "confirm_billing_cycle": "1", "merge_files": "1",
    }, files=[
        ("files", ("bundle.zip", first_zip, "application/zip")),
        ("files", ("extra.zip", second_zip, "application/zip")),
    ])
    assert response.status_code == 303
    job_id = int(response.headers["location"].split("?", 1)[0].rsplit("/", 1)[1])
    job = jobs.get_job(job_id)
    assert job["status"] == "draft" and job["merge_files"] == 1
    originals = [f for f in jobs.list_files(job_id) if f["role"] == "original"]
    assert [f["original_name"] for f in originals] == [
        "bundle.zip/rates/a/north.csv",
        "bundle.zip/rates/b/south.csv",
        "extra.zip/sub/dir/east.csv",
    ]
    page = client.get(f"/jobs/{job_id}").text
    assert "bundle.zip/rates/a/north.csv" in page
    assert "Merge into one converted deck" in page
    assert "checked" in page

    process_token = _token(page)
    assert client.post(f"/jobs/{job_id}/process",
                       data={"csrf_token": process_token}).status_code == 303
    assert job_runner.process_job(job_id) == "ready_for_review"
    converted = [f for f in jobs.list_files(job_id) if f["role"] == "converted"]
    assert len(converted) == 1
    text = pathlib.Path(converted[0]["path"]).read_text(encoding="utf-8")
    assert text.count("\n") == 4
    assert "1201200" in text and "1201201" in text and "1201202" in text
    assert jobs.get_job(job_id)["converted_row_count"] == 3


def test_zip_extracted_files_convert_separately_without_merge(client):
    _login(client)
    directory.sync_trunks(_DirPortal(), now="2026-12-15T10:00:00Z")
    token = _token(client.get("/upload").text)
    archive = _zip_payload({
        "one.csv": _one_row_csv("1201200"),
        "nested/two.csv": _one_row_csv("1201201"),
    })
    response = client.post("/upload", data={
        "csrf_token": token, "trunk_id": "87",
        "effective_date": "2027-01-01", "billing_cycle": "12/6",
        "confirm_billing_cycle": "1",
    }, files={"files": ("multi.zip", archive, "application/zip")})
    assert response.status_code == 303
    job_id = int(response.headers["location"].split("?", 1)[0].rsplit("/", 1)[1])
    assert jobs.get_job(job_id)["merge_files"] == 0
    token = _token(client.get(f"/jobs/{job_id}").text)
    assert client.post(f"/jobs/{job_id}/process",
                       data={"csrf_token": token}).status_code == 303
    assert job_runner.process_job(job_id) == "ready_for_review"
    converted = [f for f in jobs.list_files(job_id) if f["role"] == "converted"]
    assert len(converted) == 2
    assert jobs.get_job(job_id)["converted_row_count"] == 2


def test_zip_without_deck_files_is_rejected(client):
    _login(client)
    directory.sync_trunks(_DirPortal(), now="2026-12-15T10:00:00Z")
    token = _token(client.get("/upload").text)
    archive = _zip_payload({"readme.txt": "no", "notes/readme.txt": "ignore"})
    response = client.post("/upload", data={
        "csrf_token": token, "trunk_id": "87",
    }, files={"files": ("empty.zip", archive, "application/zip")})
    assert response.status_code == 400
    assert "no CSV or XLSX files" in response.text
    assert jobs.list_jobs() == []


def test_merge_flag_changes_inputs_hash():
    job = {"trunk_id": 87, "effective_date": "2027-01-01",
           "billing_cycle": "12/6", "merge_files": 0}
    files = [{"role": "original", "sha256": "abc"}]
    merged = {**job, "merge_files": 1}
    assert jobs.inputs_hash(job, files) != jobs.inputs_hash(merged, files)


def test_legacy_ready_job_without_hash_needs_reprocess():
    assert jobs.reprocess_needed(
        {"status": "ready_for_review", "converted_row_count": 2,
         "processed_inputs_hash": None}, [])
    assert not jobs.reprocess_needed(
        {"status": "draft", "converted_row_count": 2,
         "processed_inputs_hash": None}, [])


def test_daemon_skips_auto_diff_when_inputs_are_stale(tmp_path):
    job_id = _ready_job(tmp_path, compute_diff=False)
    jobs.update_job_fields(job_id, effective_date="2027-02-02")

    def no_portal():
        raise AssertionError("stale job must not trigger portal")

    report = daemon.tick(portal_factory=no_portal)
    assert not report["diffs"]
    assert jobs.get_diff_progress(job_id) is None


def test_failed_review_hidden_approval_form_when_blocked(client, tmp_path):
    job_id = _ready_job(tmp_path, csv_text=WARN_CSV, compute_diff=False)
    _login(client)

    shell = client.get(f"/jobs/{job_id}/understood").text
    assert f'action="/jobs/{job_id}/approve"' not in shell
    assert f'action="/jobs/{job_id}/schedule"' not in shell
    assert f'action="/jobs/{job_id}/rollback"' not in shell
    assert 'name="deck_type"' not in shell
    assert f"/jobs/{job_id}/review" in shell

    review = client.get(f"/jobs/{job_id}/review").text
    assert "Approval is not available" in review
    assert "Rate diff against the active deck is unavailable" in review
    assert 'name="deck_type"' not in review
    assert 'id="approve"' not in review


def test_dedicated_task_pages_are_separate(client, tmp_path):
    job_id = _ready_job(tmp_path)
    _login(client)
    review = client.get(f"/jobs/{job_id}/review").text
    assert 'action="/jobs/' + str(job_id) + '/approve"' in review
    assert 'name="deck_type"' in review
    preview = client.get(f"/jobs/{job_id}/preview").text
    assert 'name="deck_type"' not in preview
    schedule = client.get(f"/jobs/{job_id}/schedule").text
    assert "schedule-unavailable" in schedule
    rollback = client.get(f"/jobs/{job_id}/rollback").text
    assert "rollback-unavailable" in rollback
