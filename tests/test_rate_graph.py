"""Rate-distribution graph: histogram bins and the Review Deck graph tab."""
import pathlib
import re
import sys
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import config
import jobs
import rate_graph
from webapp import security
from webapp.app import create_app

PASSWORD_HASH = security.hash_password("s3cret")
TOKEN_RE = re.compile(r'name="csrf_token" value="([^"]+)"')


def test_histogram_creates_readable_price_bands():
    result = rate_graph.histogram([
        Decimal("0.0001"), Decimal("0.0005"), Decimal("0.001"),
        Decimal("0.0014"), Decimal("0.0015"), Decimal("0.002"), Decimal("0.01"),
    ])

    assert result["count"] == 7
    assert (result["min"], result["max"], result["median"]) == (
        "0.0001", "0.0100", "0.0014")
    assert result["step"] == "0.0002"
    assert result["truncated"] is True and result["overflow_count"] == 1
    assert result["buckets"][0]["count"] == 1
    assert result["buckets"][-1]["overflow"] is True
    assert result["buckets"][-1]["label"] == "≥ 0.0028"
    assert sum(bucket["count"] for bucket in result["buckets"]) == 7


def test_auto_bands_focus_on_the_concentrated_range_not_the_outliers():
    values = ([Decimal("0.0007")] * 600 + [Decimal("0.0012")] * 1000 +
              [Decimal("0.003")] * 200 + [Decimal("0.006")] * 120 +
              [Decimal("0.023")] * 10 + [Decimal("0.0696")] * 4)
    result = rate_graph.histogram(values)

    assert result["step"] == "0.0005"
    assert result["truncated"] is True
    first = result["buckets"][0]
    assert (first["low"], first["high"]) == ("0.0005", "0.0010")
    assert first["pct"] < 50.0
    assert result["buckets"][-1]["overflow"] is True
    assert result["max"] == "0.0696"
    assert sum(bucket["count"] for bucket in result["buckets"]) == len(values)


def test_manual_step_controls_band_width():
    values = [Decimal("0.001")] * 4 + [Decimal("0.003")] * 2 + [Decimal("0.02")]
    result = rate_graph.histogram(values, step=Decimal("0.005"))
    assert result["step"] == "0.0050"
    assert result["buckets"][0]["label"] == "0.0000 – 0.0050"
    assert result["buckets"][0]["count"] == 6


def test_histogram_handles_single_value_and_empty_input():
    same = rate_graph.histogram([Decimal("0.001")] * 3)
    assert same["count"] == 3 and same["all_equal"] is True
    assert len(same["buckets"]) == 1 and same["buckets"][0]["count"] == 3

    empty = rate_graph.histogram([])
    assert empty["count"] == 0 and empty["buckets"] == []


def test_compute_file_reads_selected_metric_and_skips_invalid_rows(tmp_path):
    deck = tmp_path / "converted.csv"
    deck.write_text(
        "prefix,destination,inter_rate,intra_rate,indeterminate_rate\n"
        "1201200,NANPA,0.001,0.002,0.003\n"
        "1201201,NANPA,0.003,0.004,0.005\n"
        "1201202,NANPA,bad,0.005,0.006\n"
        "1201203,NANPA,-1,0.006,0.007\n"
        "1201204,NANPA,,0.007,0.008\n", encoding="utf-8")

    inter = rate_graph.compute_file(deck, "inter")
    intra = rate_graph.compute_file(deck, "intra")
    indeterminate = rate_graph.compute_file(deck, "indeterminate")

    assert inter["metric"] == "inter" and inter["metric_label"] == "Inter rate"
    assert inter["count"] == 2 and inter["invalid"] == 3
    assert (inter["min"], inter["max"]) == ("0.0010", "0.0030")
    assert intra["count"] == 5 and intra["invalid"] == 0
    assert intra["metric_label"] == "Intra rate"
    assert indeterminate["count"] == 5
    assert rate_graph.parse_metric("nonsense") == "inter"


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


def _token(html):
    match = TOKEN_RE.search(html)
    assert match
    return match.group(1)


def _login(client):
    page = client.get("/login")
    response = client.post("/login", data={
        "username": "admin", "password": "s3cret", "csrf_token": _token(page.text)})
    assert response.status_code == 303


def _job_with_converted(tmp_path):
    job_id = jobs.create_job(trunk_id=None, status="ready_for_review")
    path = tmp_path / "converted.csv"
    path.write_text(
        "prefix,destination,inter_rate,intra_rate,indeterminate_rate,connect_fee,"
        "init_duration,increment,grace_time,effective_date\n"
        "1201200,NANPA,0.001,0.002,0.003,0,12,6,,2027-01-01\n"
        "1201201,NANPA,0.001,0.002,0.003,0,12,6,,2027-01-01\n"
        "1201202,NANPA,0.003,0.004,0.005,0,12,6,,2027-01-01\n"
        "1201203,NANPA,0.01,0.012,0.015,0,12,6,,2027-01-01\n", encoding="utf-8")
    jobs.add_file(job_id, role="original", path=str(path), sha256="x" * 64,
                  size_bytes=path.stat().st_size, original_name="deck.csv")
    jobs.add_file(job_id, role="converted", path=str(path), sha256="y" * 64,
                  size_bytes=path.stat().st_size, original_name="deck.converted.csv")
    jobs.update_job_fields(job_id, converted_row_count=4, billing_cycle="12/6",
                           billing_cycle_confirmed=1, effective_date="2027-01-01")
    return job_id


def test_graph_tab_renders_bars_summary_and_metric_switch(client, tmp_path):
    job_id = _job_with_converted(tmp_path)
    _login(client)

    page = client.get(f"/jobs/{job_id}/graph")

    assert page.status_code == 200
    html = page.text
    assert 'id="rate-graph"' in html
    assert "Prefix distribution by rate" in html
    assert "Rate graph" in html and "Preview" in html
    assert ">Full diff<" not in html
    assert "4" in html  # prefixes plotted
    assert "0.0010" in html and "0.0100" in html
    assert html.count('class="rate-bar-row"') == 15
    assert html.count('class="rate-bar-progress"') == 15
    assert "≥ 0.0038" in html
    assert 'id="graph-step"' in html
    assert '<option value="0.0005"' in html
    assert re.search(rf'href="/jobs/{job_id}/graph\?metric=intra[^"]*"', html)
    assert "Show as table" in html

    intra = client.get(f"/jobs/{job_id}/graph?metric=intra")
    assert intra.status_code == 200
    assert "Intra rate" in intra.text
    assert "0.0120" in intra.text
    assert "Invalid or" not in intra.text


def test_graph_requires_auth_and_is_unavailable_without_converted_file(client):
    assert client.get("/jobs/1/graph").status_code == 303

    job_id = jobs.create_job(trunk_id=None, status="received")
    _login(client)
    page = client.get(f"/jobs/{job_id}/graph")
    assert page.status_code == 200
    assert "no converted deck is available yet" in page.text
