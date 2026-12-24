"""Rate-distribution graph: histogram bins and the Review Deck graph tab."""
import datetime as dt
import pathlib
import re
import sys
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import config
import deck_ownership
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


def _job_with_converted(tmp_path, *, status="ready_for_review"):
    job_id = jobs.create_job(trunk_id=None, status=status)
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
    assert "Rate Chart — New Deck #" in html
    assert "Rate Chart" in html and "Preview" in html
    assert "Prefix distribution by rate" not in html
    assert ">Full diff<" not in html
    assert "4" in html  # prefixes plotted
    assert "0.0010" in html and "0.0100" in html
    assert html.count('class="rate-combo-bar new"') == 15
    assert html.count('class="rate-combo-marker new"') == 15
    assert 'class="rate-combo-line new"' in html
    assert 'class="rate-combo-bar old"' not in html
    assert 'class="rate-combo-line old"' not in html
    assert "Cumulative Prefixes" in html and "Cumulative Share" in html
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
    assert "no new deck is available yet" in page.text


def _save_comparison_diff(job_id, *, active_deck_id=203):
    rows = [
        {"prefix": "1201200", "change": "increase", "pct_inter": "100.00",
         "old_inter": "0.001", "new_inter": "0.002",
         "old_intra": "0.010", "new_intra": "0.020",
         "old_indet": "0.100", "new_indet": "0.200"},
        {"prefix": "1201201", "change": "decrease", "pct_inter": "-66.67",
         "old_inter": "0.003", "new_inter": "0.001",
         "old_intra": "0.030", "new_intra": "0.010",
         "old_indet": "0.300", "new_indet": "0.100"},
        {"prefix": "1201202", "change": "new", "pct_inter": None,
         "old_inter": None, "new_inter": "0.005",
         "old_intra": None, "new_intra": "0.050",
         "old_indet": None, "new_indet": "0.500"},
        {"prefix": "1201203", "change": "removed", "pct_inter": None,
         "old_inter": "0.007", "new_inter": None,
         "old_intra": "0.070", "new_intra": None,
         "old_indet": "0.700", "new_indet": None},
    ]
    jobs.save_diff(job_id, {
        "active_deck_id": active_deck_id,
        "counts": {"prefix_count": 4, "active_prefix_count": 3,
                   "new": 1, "removed": 1, "increase": 1, "decrease": 1},
        "avg_change_pct": {"inter_rate": 10.0}, "billing_terms_changed": 0,
        "computed_at": "2026-12-15T12:00:00Z",
    }, rows)


def test_compare_histograms_uses_shared_bands_and_overlaid_counts():
    old_values = [Decimal("0.001")] * 4 + [Decimal("0.003")] * 2
    new_values = [Decimal("0.001")] * 6 + [Decimal("0.002")]
    result = rate_graph.compare_histograms(
        old_values, new_values, step=Decimal("0.002"))

    assert result["step"] == "0.0020"
    assert len(result["buckets"]) == 2
    assert result["old"]["count"] == 6 and result["new"]["count"] == 7
    assert (result["old"]["min"], result["old"]["max"], result["old"]["median"]) == (
        "0.0010", "0.0030", "0.0010")
    assert (result["new"]["min"], result["new"]["max"], result["new"]["median"]) == (
        "0.0010", "0.0020", "0.0010")
    first, last = result["buckets"]
    assert (first["old_count"], first["new_count"], first["diff"]) == (4, 6, 2)
    assert (last["old_count"], last["new_count"], last["diff"]) == (2, 1, -1)
    assert last["last"] is True
    assert sum(b["old_count"] for b in result["buckets"]) == 6
    assert sum(b["new_count"] for b in result["buckets"]) == 7


def test_compare_histograms_has_one_shared_overflow_bucket():
    old_values = [Decimal("0.001")] * 4 + [Decimal("0.015")] * 2
    new_values = [Decimal("0.002")] * 3 + [Decimal("0.020")]
    result = rate_graph.compare_histograms(
        old_values, new_values, step=Decimal("0.001"))

    assert result["truncated"] is True
    assert result["overflow_old"] == 2 and result["overflow_new"] == 1
    assert result["buckets"][-1]["label"] == "≥ 0.0150"
    assert result["buckets"][-1]["old_count"] == 2
    assert result["buckets"][-1]["new_count"] == 1
    assert result["buckets"][-1]["overflow"] is True
    assert result["old"]["max"] == "0.0150"
    assert result["new"]["max"] == "0.0200"


def test_compare_values_skips_invalid_and_blank_rows_per_series():
    result = rate_graph.compare_values(
        ["0.001", "", "bad", "-1"], ["0.002", "0.003", "", None])

    assert result["old"]["count"] == 1 and result["old"]["invalid"] == 3
    assert result["new"]["count"] == 2 and result["new"]["invalid"] == 2
    assert sum(b["old_count"] for b in result["buckets"]) == 1
    assert sum(b["new_count"] for b in result["buckets"]) == 2

    empty = rate_graph.compare_values([], [])
    assert empty["old"]["count"] == 0 and empty["new"]["count"] == 0
    assert empty["buckets"] == []


def test_diff_rate_values_reads_each_metric_columns():
    job_id = jobs.create_job()
    _save_comparison_diff(job_id)

    inter = jobs.diff_rate_values(job_id, "inter")
    assert inter["rows"] == 4
    assert inter["old"] == ["0.001", "0.003", "0.007"]
    assert inter["new"] == ["0.002", "0.001", "0.005"]

    intra = jobs.diff_rate_values(job_id, "intra")
    assert intra["old"] == ["0.010", "0.030", "0.070"]
    assert intra["new"] == ["0.020", "0.010", "0.050"]

    indeterminate = jobs.diff_rate_values(job_id, "indeterminate")
    assert indeterminate["old"] == ["0.100", "0.300", "0.700"]
    assert indeterminate["new"] == ["0.200", "0.100", "0.500"]


def test_graph_compares_uploaded_deck_with_active_deck(client, tmp_path):
    job_id = _job_with_converted(tmp_path)
    extra = tmp_path / "part2.csv"
    extra.write_text("prefix,destination,inter_rate\n1201299,NANPA,0.005\n",
                     encoding="utf-8")
    jobs.add_file(job_id, role="converted", path=str(extra), sha256="z" * 64,
                  size_bytes=extra.stat().st_size,
                  original_name="part2.converted.csv")
    jobs.update_job_fields(job_id, requested_deck_name="BTCL TNT 12/27/2026")
    deck_ownership.record(203, name="BTCL TNT 12/16/2026", source="test")
    _save_comparison_diff(job_id)
    _login(client)

    page = client.get(f"/jobs/{job_id}/graph")

    assert page.status_code == 200
    html = page.text
    assert "Rate Chart — BTCL TNT 12/27/2026 vs BTCL TNT 12/16/2026" in html
    assert "Rate comparison" not in html
    assert "new deck vs current deck #203" not in html
    assert 'class="rate-combo-chart"' in html
    assert html.count('class="rate-combo-bar new"') == 12
    assert html.count('class="rate-combo-bar old"') == 12
    assert 'class="rate-combo-line new"' in html and 'class="rate-combo-line old"' in html
    assert html.count('class="rate-combo-marker new"') == 12
    assert html.count('class="rate-combo-marker old"') == 12
    assert "New Deck" in html and "Current Deck" in html
    assert "Uploaded Deck" not in html and "Active Deck" not in html
    assert ">NEW<" not in html and ">OLD<" not in html
    assert "0.0070" in html and "0.0050" in html
    assert "Band Difference" in html and "Cumulative Difference" in html
    assert "New Deck Cumulative" in html and "Current Deck Cumulative" in html
    assert "Bars show prefixes in each rate band" in html
    assert "Solid green line = New Deck cumulative" in html
    assert "dashed gold line = Current Deck cumulative" in html
    assert "New Deck cumulative Below 0.0025: 2 prefixes (66.7%)" in html
    assert "Current Deck cumulative Below 0.0025: 1 prefixes (33.3%)" in html
    css_dir = pathlib.Path(__file__).parent.parent / "webapp/static/css"
    css = "\n".join(path.read_text(encoding="utf-8") for path in sorted(css_dir.glob("*.css")))
    assert "stroke-dasharray: 7 5" in css
    assert ".rate-combo-marker.old { fill: none;" in css
    assert "Show as table" in html
    assert 'id="graph-file"' not in html
    assert "converted deck" not in html

    intra = client.get(f"/jobs/{job_id}/graph?metric=intra")
    assert intra.status_code == 200
    assert "Intra rate" in intra.text
    assert "0.0700" in intra.text and "0.0500" in intra.text
    assert "Rate Chart" in intra.text and "BTCL TNT 12/16/2026" in intra.text


def test_graph_comparison_respects_manual_band_width(client, tmp_path):
    job_id = _job_with_converted(tmp_path)
    _save_comparison_diff(job_id)
    _login(client)

    page = client.get(f"/jobs/{job_id}/graph?metric=inter&step=0.002")

    assert page.status_code == 200
    assert "Band width: 0.0020." in page.text
    assert "0.0000 &ndash; 0.0020" in page.text
    assert "0.0060 &ndash; 0.0080 (inclusive)" in page.text
    assert '<option value="0.002" selected' in page.text
    assert page.text.count('class="rate-combo-bar old"') == 4
    assert page.text.count('class="rate-combo-bar new"') == 4
    assert page.text.count('class="rate-combo-marker new"') == 4


def test_graph_comparison_reports_skipped_invalid_rates(client, tmp_path):
    job_id = _job_with_converted(tmp_path)
    jobs.save_diff(job_id, {
        "active_deck_id": 203, "counts": {"prefix_count": 2},
        "avg_change_pct": None, "billing_terms_changed": 0,
        "computed_at": "2026-12-15T12:00:00Z",
    }, [
        {"prefix": "1201200", "change": "increase",
         "old_inter": "0.001", "new_inter": "0.002"},
        {"prefix": "1201201", "change": "increase",
         "old_inter": "", "new_inter": "bad"},
    ])
    _login(client)

    page = client.get(f"/jobs/{job_id}/graph")

    assert page.status_code == 200
    assert "Invalid or blank rows skipped: New Deck 1, Current Deck 1." in page.text
    assert "Rate Chart — New Deck #" in page.text and "vs Current Deck #203" in page.text
    assert re.search(
        r"Prefixes plotted</th>\s*<td>1</td>\s*<td>1</td>", page.text)
    assert page.text.count('class="rate-combo-bar old"') == 10
    assert page.text.count('class="rate-combo-bar new"') == 10


def test_graph_falls_back_to_uploaded_deck_when_comparison_is_unavailable(
        client, tmp_path):
    job_id = _job_with_converted(tmp_path)
    _save_comparison_diff(job_id, active_deck_id=None)
    _login(client)

    page = client.get(f"/jobs/{job_id}/graph")
    assert page.status_code == 200
    assert "No current deck is assigned to this trunk" in page.text
    assert 'class="rate-combo-bar old"' not in page.text
    assert 'class="rate-combo-line old"' not in page.text
    assert 'class="rate-combo-bar new"' in page.text
    assert 'class="rate-combo-line new"' in page.text


def test_graph_explains_pending_diff_and_aged_out_detail(client, tmp_path):
    pending_id = _job_with_converted(tmp_path)
    _login(client)
    pending = client.get(f"/jobs/{pending_id}/graph")
    assert "rate diff is still being computed" in pending.text
    assert 'class="rate-combo-bar old"' not in pending.text

    pruned_id = _job_with_converted(tmp_path, status="active")
    _save_comparison_diff(pruned_id)
    stamp = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=60)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")
    result = jobs.prune_expired_diff_details(now=stamp)
    assert pruned_id in result["job_ids"]
    pruned = client.get(f"/jobs/{pruned_id}/graph")
    assert pruned.status_code == 200
    assert "Per-prefix diff detail aged out" in pruned.text
    assert 'class="rate-combo-bar old"' not in pruned.text
    assert 'class="rate-combo-bar new"' in pruned.text


def test_compare_histograms_cumulative_totals_run_from_top_to_bottom():
    old_values = [Decimal("0.001")] * 4 + [Decimal("0.003")] * 2
    new_values = [Decimal("0.001")] * 6 + [Decimal("0.002")]
    result = rate_graph.compare_histograms(
        old_values, new_values, step=Decimal("0.002"))

    first, last = result["buckets"]
    assert first["new_cumulative"] == 6 and first["old_cumulative"] == 4
    assert first["cumulative_diff"] == 2
    assert first["new_cumulative_pct"] == 85.7
    assert first["old_cumulative_pct"] == 66.7
    assert first["cumulative_label"] == "Below 0.0020"
    assert last["new_cumulative"] == 7 and last["old_cumulative"] == 6
    assert last["cumulative_diff"] == 1
    assert last["new_cumulative_pct"] == 100.0
    assert last["old_cumulative_pct"] == 100.0
    assert last["cumulative_label"] == "Up To 0.0040 (Inclusive)"


def test_single_histogram_cumulative_reaches_total_at_overflow_bucket():
    result = rate_graph.histogram([
        Decimal("0.0001"), Decimal("0.0005"), Decimal("0.001"),
        Decimal("0.0014"), Decimal("0.0015"), Decimal("0.002"), Decimal("0.01"),
    ])
    buckets = result["buckets"]
    running = [bucket["cumulative_count"] for bucket in buckets]
    assert running == sorted(running)
    assert running[-1] == 7 == result["count"]
    assert buckets[-1]["cumulative_pct"] == 100.0
    assert buckets[-1]["cumulative_label"] == "All Rates (≥ 0.0028)"
    assert all(bucket["cumulative_pct"] <= 100.0 for bucket in buckets)
    assert all(bucket["cumulative_count"] == bucket["count"]
               for bucket in buckets[:1])


def test_graph_combined_chart_shows_band_bars_and_cumulative_lines(client, tmp_path):
    job_id = _job_with_converted(tmp_path)
    jobs.update_job_fields(job_id, requested_deck_name="BTCL TNT 12/27/2026")
    deck_ownership.record(203, name="BTCL TNT 12/16/2026", source="test")
    _save_comparison_diff(job_id)
    _login(client)

    page = client.get(f"/jobs/{job_id}/graph")

    assert page.status_code == 200
    html = page.text
    assert "Prefix distribution and cumulative coverage by price band" in html
    assert 'class="rate-combo-chart"' in html
    assert 'class="rate-combo-line new"' in html and 'class="rate-combo-line old"' in html
    assert html.count('class="rate-combo-bar new"') == 12
    assert html.count('class="rate-combo-bar old"') == 12
    assert "New Deck Cumulative" in html and "Current Deck Cumulative" in html
    assert "Cumulative Difference" in html
    assert "New Deck cumulative Below 0.0025: 2 prefixes (66.7%)" in html
    assert "Current Deck cumulative Below 0.0025: 1 prefixes (33.3%)" in html
    assert "New Deck cumulative Up To 0.0070 (Inclusive): 3 prefixes (100.0%)" in html
    assert "Band Counts" not in html and "rate-graph-view" not in html


def test_single_deck_combined_chart_contains_full_cumulative_total(client, tmp_path):
    job_id = _job_with_converted(tmp_path)
    _login(client)

    page = client.get(f"/jobs/{job_id}/graph")

    assert page.status_code == 200
    html = page.text
    assert "Prefix distribution and cumulative coverage by price band" in html
    assert html.count('class="rate-combo-bar new"') == 15
    assert html.count('class="rate-combo-marker new"') == 15
    assert 'class="rate-combo-line new"' in html
    assert 'class="rate-combo-bar old"' not in html
    assert "Cumulative Prefixes" in html and "Cumulative Share" in html
    assert "New Deck cumulative All Rates (≥ 0.0038): 4 prefixes (100.0%)" in html
    assert "Show as table" in html
