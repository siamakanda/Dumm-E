"""Review Deck diff coverage: removed full-diff page, inline filters and CSV download."""
import pathlib
import re
import sys
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import config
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
    jobs.update_job_fields(job_id, billing_cycle_confirmed=1)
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


def test_old_diff_page_redirects_to_review_diff(client, tmp_path):
    job_id = _with_diff(tmp_path)
    _login(client)

    response = client.get(f"/jobs/{job_id}/diff")

    assert response.status_code == 303
    assert response.headers["location"] == f"/jobs/{job_id}/review#review-diff"


def test_review_diff_filters_search_and_paginates(client, tmp_path):
    job_id = _with_diff(tmp_path)
    _login(client)

    full = client.get(f"/jobs/{job_id}/review")
    assert full.status_code == 200
    assert "1201200" in full.text and "1201299" in full.text
    assert f'href="/jobs/{job_id}/diff.csv"' in full.text

    increased = client.get(f"/jobs/{job_id}/review?change=increase")
    assert "1201200" in increased.text and "1201299" not in increased.text
    searched = client.get(f"/jobs/{job_id}/review?q=1299")
    assert "1201299" in searched.text and "1201200" not in searched.text


def test_review_comparison_uses_split_prefix_search_and_professional_labels(client, tmp_path):
    job_id = _with_diff(tmp_path)
    _login(client)

    html = client.get(f"/jobs/{job_id}/review").text

    assert "Rate Comparison" in html
    assert "Current Deck:" in html and "New Deck:" in html
    assert "Current Inter Rate" in html and "New Inter Rate" in html
    assert "Rate Increased" in html and "Rate Decreased" in html
    assert "No Rate Change" in html
    assert '<th scope="col">Delta' not in html and "Live inter" not in html
    assert "+100.00%" in html and "-50.00%" in html
    assert "Terms changed" not in html

    npa = client.get(f"/jobs/{job_id}/review?npa=201").text
    assert 'title="1201200"' in npa and 'title="1201299"' in npa
    assert 'title="1201200"' in npa and ">201<" in npa
    nxx = client.get(f"/jobs/{job_id}/review?npa=201&nxx=299").text
    assert 'title="1201299"' in nxx and 'title="1201200"' not in nxx
    full = client.get(f"/jobs/{job_id}/review?q=1201299").text
    assert 'title="1201299"' in full and 'title="1201200"' not in full

    unchanged = client.get(f"/jobs/{job_id}/review?change=unchanged").text
    assert "No Rate Change" in unchanged
    # 1201202 has the same rate but different billing terms; it is still No Rate Change.
    assert "202" in unchanged


def test_review_no_change_collapses_unchanged_table_and_normalizes_rates(client, tmp_path):
    job_id = _processed(tmp_path)
    rows = [{
        "prefix": f"1201{index:03d}", "change": "unchanged",
        "old_inter": "0.001000", "new_inter": "0.001", "pct_inter": 0,
    } for index in range(13)]
    jobs.save_diff(job_id, {
        "active_deck_id": 7,
        "counts": {"new": 0, "removed": 0, "increase": 0, "decrease": 0,
                   "unchanged": 13, "prefix_count": 13, "active_prefix_count": 13},
        "avg_change_pct": None, "billing_terms_changed": 0,
        "computed_at": "2026-12-15T12:00:00Z"}, rows)
    _login(client)

    html = client.get(f"/jobs/{job_id}/review").text

    assert "No per-prefix rate changes" in html
    assert "All 13 compared prefixes match the current deck." in html
    assert '<details class="review-no-change-table">' in html
    assert "Show all 13 unchanged comparisons" in html
    assert "page=2#review-diff" in html
    assert "Page 1 of 2" in html
    assert '<td class="mono rate-col">0.001000</td>' in html
    assert '<td class="mono rate-col muted">0.00%</td>' in html
    assert "<td class=\"mono\">0.001<" not in html

    second = client.get(f"/jobs/{job_id}/review?page=2").text
    assert "No per-prefix rate changes" in second
    assert '<details class="review-no-change-table">' not in second
    assert "Show all 13 unchanged comparisons" not in second
    assert "Page 2 of 2" in second


def test_review_changes_only_filter_excludes_unchanged_rows(client, tmp_path):
    job_id = _with_diff(tmp_path)
    _login(client)

    page = client.get(f"/jobs/{job_id}/review")
    assert 'name="change"' in page.text
    assert 'value="changed"' in page.text
    assert "Changes Only" in page.text

    changed = client.get(f"/jobs/{job_id}/review?change=changed").text
    assert "1201200" in changed      # rate increased
    assert "1201201" in changed      # rate decreased
    assert "1201203" in changed      # new
    assert "1201299" in changed      # removed
    assert "1201202" not in changed  # unchanged rate


def test_review_diff_pagination_adds_first_last_and_page_jump(client, tmp_path):
    job_id = _processed(tmp_path)
    rows = [{
        "prefix": f"1202{index:03d}", "change": "new",
        "old_inter": None, "new_inter": "0.001", "pct_inter": None,
    } for index in range(25)]
    jobs.save_diff(job_id, {
        "active_deck_id": 7,
        "counts": {"new": 25, "removed": 0, "increase": 0, "decrease": 0,
                   "unchanged": 0, "prefix_count": 25, "active_prefix_count": 0},
        "avg_change_pct": None, "billing_terms_changed": 0,
        "computed_at": "2026-12-15T12:00:00Z"}, rows)
    _login(client)

    html = client.get(f"/jobs/{job_id}/review").text

    assert "No per-prefix rate changes" not in html
    assert "25 comparisons" in html
    assert "Page 1 of 3" in html
    assert "page=3#review-diff" in html
    assert 'id="review-page-input"' in html
    assert 'max="3"' in html
    assert f'href="/jobs/{job_id}/review?page=2#review-diff"' in html

    second = client.get(f"/jobs/{job_id}/review?page=2").text
    assert "Page 2 of 3" in second
    assert f'href="/jobs/{job_id}/review#review-diff">First</a>' in second
    assert f'href="/jobs/{job_id}/review?page=3#review-diff"' in second


def test_review_diff_shows_unavailable_and_retry(client, tmp_path):
    job_id = _with_diff(tmp_path, error="portal down")
    _login(client)

    page = client.get(f"/jobs/{job_id}/review")

    assert page.status_code == 200
    assert "Rate comparison against the current deck is unavailable" in page.text
    assert "Retry diff" in page.text
    assert "Approval is not available yet" in page.text
    assert 'name="deck_type"' not in page.text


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
