"""Diff store queries: filters, sort, pagination and the 100k-row speed budget."""
import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import db
import jobs


def test_query_diff_rows_filters_and_sorts():
    job_id = jobs.create_job()
    rows = [
        {"prefix": "1201200", "change": "increase", "old_inter": "0.001",
         "new_inter": "0.002", "pct_inter": "100.00"},
        {"prefix": "1201201", "change": "decrease", "old_inter": "0.002",
         "new_inter": "0.001", "pct_inter": "-50.00"},
        {"prefix": "1201202", "change": "new", "new_inter": "0.003", "pct_inter": None},
        {"prefix": "1201299", "change": "removed", "old_inter": "0.004", "pct_inter": None},
    ]
    jobs.save_diff(job_id, {"active_deck_id": 7, "counts": {"new": 1},
                            "avg_change_pct": None, "billing_terms_changed": 0,
                            "computed_at": "2026-12-15T12:00:00Z"}, rows)

    only_inc, total = jobs.query_diff_rows(job_id, change="increase")
    assert total == 1 and only_inc[0]["prefix"] == "1201200"

    searched, total = jobs.query_diff_rows(job_id, q="1201201")
    assert total == 1 and searched[0]["change"] == "decrease"

    by_pct, _ = jobs.query_diff_rows(job_id, sort="pct", order="desc")
    non_null = [r for r in by_pct if r["pct_inter"] is not None]
    assert [r["prefix"] for r in non_null] == ["1201200", "1201201"]

    by_prefix_desc, _ = jobs.query_diff_rows(job_id, sort="prefix", order="desc")
    assert by_prefix_desc[0]["prefix"] == "1201299"

    page1, _ = jobs.query_diff_rows(job_id, page=1, page_size=2)
    page2, _ = jobs.query_diff_rows(job_id, page=2, page_size=2)
    assert len(page1) == 2 and len(page2) == 2

    listed = jobs.list_diff_rows(job_id)
    assert len(listed) == 4 and listed[0]["prefix"] == "1201200"


def test_100k_row_diff_page_query_is_fast():
    job_id = jobs.create_job()
    conn = db.connect()
    try:
        with conn:
            conn.executemany(
                "INSERT INTO job_diff_rows"
                " (job_id, prefix, change, old_inter, new_inter, pct_inter)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                ((job_id, f"1{i:06d}", "increase" if i % 2 else "decrease",
                  "0.001", "0.002", f"{(i % 100) - 50}.50")
                 for i in range(100_000)))
            conn.execute(
                "INSERT INTO job_diff_summary"
                " (job_id, active_deck_id, counts_json, billing_terms_changed, computed_at)"
                " VALUES (?, 7, '{}', 0, '2026-12-15T12:00:00Z')", (job_id,))
    finally:
        conn.close()

    start = time.perf_counter()
    rows, total = jobs.query_diff_rows(job_id, sort="pct", order="desc", page=2,
                                       page_size=100)
    elapsed = time.perf_counter() - start

    assert total == 100_000
    assert len(rows) == 100
    assert elapsed < 0.3
