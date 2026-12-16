"""D3 rate diff page: cards, filters, sort, pagination, banners, CSV download."""
import pathlib
import re
import sys
import time

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import config
import db
import diff_runner
import directory
import job_runner
import jobs
from webapp import security
from webapp.app import create_app

PASSWORD_HASH = security.hash_password("s3cret")
TOKEN_RE = re.compile(r'name="csrf_token" value="([^"]+)"')

DIFF_CSV = (
    "Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur,Effective Date\n"
    "1201200,0.0020,0.0020,12,6,2027-01-01\n"
    "1201201,0.0005,0.0005,12,6,2027-01-01\n"
    "1201202,0.0030,0.0030,12,6,2027-01-01\n"
    "1201203,0.0010,0.0010,12,6,2027-01-01\n"
)


class _DirPortal:
    def list_carriers(self):
        return [{"id": 59, "name": "BTCL Test Carrier"}]

    def list_trunks(self):
        return [{"id": 87, "carrier_id": 59, "name": "BTCL TNT TRUNK",
                 "rate_deck_id": 203}]


class ActivePortal:
    def __init__(self, *, deck_id=7, rows=None, error=None):
        self.deck_id = deck_id
        self.rows = rows or []
        self.error = error

    def get_trunk_active_deck_id(self, trunk_id):
        if self.error:
            raise RuntimeError(self.error)
        return self.deck_id

    def get_deck_rows(self, deck_id):
        if self.error:
            raise RuntimeError(self.error)
        return self.rows


def _active(prefix, inter, *, connect_fee="0"):
    return {"prefix": prefix, "inter_rate": inter, "intra_rate": inter,
            "indeterminate_rate": inter, "connect_fee": connect_fee,
            "init_duration": "12", "increment": "6", "grace_time": ""}


ACTIVE_ROWS = [
    _active("1201200", "0.0010"),
    _active("1201201", "0.0010"),
    _active("1201202", "0.0030", connect_fee="0.5"),
    _active("1201299", "0.0040"),
]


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
    assert match, "no csrf_token field in the page"
    return match.group(1)


def _login(client) -> None:
    page = client.get("/login")
    response = client.post("/login", data={
        "username": "admin", "password": "s3cret", "csrf_token": _token(page.text)})
    assert response.status_code == 303


def _processed(tmp_path, csv_text=DIFF_CSV):
    directory.sync_trunks(_DirPortal(), now="2026-12-15T10:00:00Z")
    job_id = jobs.create_job(trunk_id=87)
    path = tmp_path / "deck.csv"
    path.write_text(csv_text, encoding="utf-8")
    jobs.add_file(job_id, role="original", path=str(path), sha256="x" * 64,
                  size_bytes=len(csv_text), original_name="deck.csv")
    job_runner.process_job(job_id)
    return job_id


def _with_diff(tmp_path, *, rows=ACTIVE_ROWS, deck_id=7, error=None):
    job_id = _processed(tmp_path)
    diff_runner.compute_diff(ActivePortal(deck_id=deck_id, rows=rows, error=error),
                             job_id, now="2026-12-15T12:00:00Z")
    return job_id


def _save_custom_diff(job_id, counts, rows):
    jobs.save_diff(job_id, {
        "active_deck_id": counts.pop("_active_deck_id", 7), "counts": counts,
        "avg_change_pct": None, "billing_terms_changed": 0,
        "computed_at": "2026-12-15T12:00:00Z"}, rows)


def test_diff_page_shows_header_cards_rows_and_averages(client, tmp_path):
    job_id = _with_diff(tmp_path)
    _login(client)

    page = client.get(f"/jobs/{job_id}/diff")

    assert page.status_code == 200
    html = page.text
    assert "Compared with deck" in html and "#7" in html
    assert "BTCL TNT TRUNK" in html and "2026-12-15 12:00 UTC" in html
    for label in ("New", "Removed", "Increased", "Decreased", "Billing-term changes"):
        assert label in html
    assert "1201200" in html and "increase" in html and "100.00%" in html
    assert "1201201" in html and "decrease" in html
    assert "1201203" in html and "new" in html
    assert "1201299" in html and "removed" in html
    assert "terms changed" in html
    assert "Avg % change inter_rate" in html and "16.67%" in html
    assert f"/jobs/{job_id}/diff.csv" in html


def test_diff_filters_search_sort_and_pagination(client, tmp_path, monkeypatch):
    job_id = _with_diff(tmp_path)
    _login(client)

    filtered = client.get(f"/jobs/{job_id}/diff?change=increase")
    assert "1201200" in filtered.text and "1201201" not in filtered.text

    searched = client.get(f"/jobs/{job_id}/diff?q=1201201")
    assert "1201201" in searched.text and "1201200" not in searched.text

    by_pct = client.get(f"/jobs/{job_id}/diff?sort=pct&order=desc")
    assert by_pct.text.index("1201200") < by_pct.text.index("1201201")
    by_code = client.get(f"/jobs/{job_id}/diff?sort=prefix&order=desc")
    assert by_code.text.index("1201299") < by_code.text.index("1201200")

    from webapp.routes import job_pages as jobs_route
    monkeypatch.setattr(jobs_route, "DIFF_PAGE_SIZE", 2)
    first = client.get(f"/jobs/{job_id}/diff")
    second = client.get(f"/jobs/{job_id}/diff?page=2")
    assert "Page 1 of 3" in first.text
    assert "Page 2 of 3" in second.text


def test_delta_banner_triggers_only_below_threshold(client, tmp_path):
    job_id = _processed(tmp_path)
    _login(client)
    rows = [{"prefix": "1201200", "change": "new", "new_inter": "0.001"}]

    _save_custom_diff(job_id, {
        "new": 2, "removed": 0, "increase": 0, "decrease": 0, "unchanged": 0,
        "prefix_count": 2, "active_prefix_count": 10}, rows)
    small = client.get(f"/jobs/{job_id}/diff")
    assert "Full-vs-Delta warning" in small.text and "20%" in small.text

    _save_custom_diff(job_id, {
        "new": 1, "removed": 0, "increase": 0, "decrease": 0, "unchanged": 0,
        "prefix_count": 9, "active_prefix_count": 10}, rows)
    full = client.get(f"/jobs/{job_id}/diff")
    assert "Full-vs-Delta warning" not in full.text


def test_unavailable_active_deck_shows_red_banner_and_blocks(client, tmp_path):
    job_id = _with_diff(tmp_path, error="portal down")
    _login(client)

    page = client.get(f"/jobs/{job_id}/diff")

    assert page.status_code == 200
    assert "Could not read the active deck" in page.text
    assert "portal down" in page.text
    assert "approval is blocked" in page.text


def test_diff_not_computed_yet(client, tmp_path):
    job_id = _processed(tmp_path)
    _login(client)

    page = client.get(f"/jobs/{job_id}/diff")

    assert page.status_code == 200
    assert "Not computed yet" in page.text


def test_diff_csv_download_is_attachment_and_formula_safe(client, tmp_path):
    job_id = _with_diff(tmp_path)
    _login(client)

    response = client.get(f"/jobs/{job_id}/diff.csv")

    assert response.status_code == 200
    assert "attachment" in response.headers["content-disposition"]
    assert "text/csv" in response.headers["content-type"]
    lines = response.text.splitlines()
    assert lines[0] == ("prefix,change,old_inter,new_inter,old_intra,new_intra,"
                        "old_indet,new_indet,pct_inter")
    assert any(line.startswith("1201200,increase,") for line in lines)

    _save_custom_diff(job_id, {"new": 1, "prefix_count": 1,
                               "active_prefix_count": 1},
                      [{"prefix": '=HYPERLINK("http://evil")', "change": "new",
                        "new_inter": "0.001"}])
    guarded = client.get(f"/jobs/{job_id}/diff.csv")
    assert "'=HYPERLINK" in guarded.text
    assert "\n=HYPERLINK" not in guarded.text


def test_diff_page_has_no_inline_script_or_style(client, tmp_path):
    job_id = _with_diff(tmp_path)
    _login(client)

    html = client.get(f"/jobs/{job_id}/diff").text

    assert not re.search(r"<script(?![^>]*\bsrc=)", html)
    assert not re.search(r"\sstyle=", html)


def test_100k_row_diff_page_is_fast(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "WEB_USERNAME", "admin")
    monkeypatch.setattr(config, "WEB_PASSWORD_HASH", PASSWORD_HASH)
    monkeypatch.setattr(config, "WEB_SECRET_KEY", "test-secret-key")
    monkeypatch.setattr(config, "WEB_COOKIE_SECURE", False)
    monkeypatch.setattr(security, "login_throttle", security.LoginThrottle())
    directory.sync_trunks(_DirPortal(), now="2026-12-15T10:00:00Z")
    job_id = jobs.create_job(trunk_id=87)
    conn = db.connect()
    try:
        with conn:
            conn.executemany(
                "INSERT INTO job_diff_rows"
                " (job_id, prefix, change, old_inter, new_inter, pct_inter)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                ((job_id, f"1{i:06d}", "increase" if i % 2 else "decrease",
                  "0.001", "0.002", f"{(i % 100) - 50}.50") for i in range(100_000)))
            conn.execute(
                "INSERT INTO job_diff_summary"
                " (job_id, active_deck_id, counts_json, billing_terms_changed, computed_at)"
                " VALUES (?, 7, '{\"prefix_count\": 100000, \"active_prefix_count\": 100000}'"
                ", 0, '2026-12-15T12:00:00Z')", (job_id,))
    finally:
        conn.close()
    client = TestClient(create_app(), follow_redirects=False)
    _login(client)

    start = time.perf_counter()
    page = client.get(f"/jobs/{job_id}/diff?sort=pct&order=desc")
    elapsed = time.perf_counter() - start

    assert page.status_code == 200
    assert "Page 1 of 1000" in page.text
    assert elapsed < 0.3
