"""Queue query: filters, attention ordering and pagination."""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import db
import directory
import jobs


class _Portal:
    def list_carriers(self):
        return [{"id": 59, "name": "BTCL Test Carrier"},
                {"id": 60, "name": "Other Carrier"}]

    def list_trunks(self):
        return [{"id": 87, "carrier_id": 59, "name": "BTCL TNT TRUNK", "rate_deck_id": 203},
                {"id": 88, "carrier_id": 60, "name": "OTHER TRUNK", "rate_deck_id": 204}]


def setup_function():
    directory.sync_trunks(_Portal())


def test_attention_ordering_puts_needs_input_and_failed_first():
    received = jobs.create_job(status="received")
    uploaded = jobs.create_job(status="uploaded")
    ready = jobs.create_job(status="ready_for_review")
    needs = jobs.create_job(status="needs_input")
    failed = jobs.create_job(status="failed")

    rows, total = jobs.queue_jobs()

    statuses = [row["status"] for row in rows]
    assert total == 5
    assert set(statuses[:2]) == {"needs_input", "failed"}
    assert statuses[2] == "ready_for_review"
    assert statuses[3] == "uploaded"
    assert statuses[4] == "received"
    assert {row["id"] for row in rows} == {received, uploaded, ready, needs, failed}


def test_filters_status_trunk_and_search():
    a = jobs.create_job(status="received", trunk_id=87)
    b = jobs.create_job(status="ready_for_review", trunk_id=88)
    jobs.add_file(a, role="original", path="/x/a.csv", sha256="1", size_bytes=1,
                  original_name="golden-deck.csv")

    rows, total = jobs.queue_jobs(statuses=["received"])
    assert total == 1 and rows[0]["id"] == a
    assert rows[0]["file_count"] == 1
    assert rows[0]["carrier_name"] == "BTCL Test Carrier"

    rows, total = jobs.queue_jobs(trunk_id=88)
    assert total == 1 and rows[0]["id"] == b

    rows, total = jobs.queue_jobs(q="golden")
    assert total == 1 and rows[0]["id"] == a

    rows, total = jobs.queue_jobs(q="Other Carrier")
    assert total == 1 and rows[0]["id"] == b


def test_pagination_reports_total_and_slices():
    ids = [jobs.create_job(status="received") for _ in range(5)]

    first, total = jobs.queue_jobs(page=1, page_size=2)
    second, _ = jobs.queue_jobs(page=2, page_size=2)

    assert total == 5
    assert len(first) == 2 and len(second) == 2
    assert {r["id"] for r in first}.isdisjoint({r["id"] for r in second})
    assert set(ids) >= {r["id"] for r in first}
