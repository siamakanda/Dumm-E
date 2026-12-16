"""Worker-side rate diff: comparison, persistence, unavailable/no-active handling."""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import os
import time

import config
import diff_runner
import job_runner
import jobs

DIFF_CSV = (
    "Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur,Effective Date\n"
    "1201200,0.0020,0.0020,12,6,2027-01-01\n"
    "1201201,0.0005,0.0005,12,6,2027-01-01\n"
    "1201202,0.0030,0.0030,12,6,2027-01-01\n"
    "1201203,0.0010,0.0010,12,6,2027-01-01\n"
)


class _Portal:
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


def _seed_trunk():
    import db
    conn = db.connect()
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


def _processed_job(tmp_path, csv_text=DIFF_CSV):
    _seed_trunk()
    job_id = jobs.create_job(trunk_id=87)
    path = tmp_path / "deck.csv"
    path.write_text(csv_text, encoding="utf-8")
    jobs.add_file(job_id, role="original", path=str(path), sha256="x" * 64,
                  size_bytes=len(csv_text), original_name="deck.csv")
    job_runner.process_job(job_id)
    return job_id


def test_active_rows_are_cached_across_repeated_diffs(tmp_path):
    job_one = _processed_job(tmp_path)
    job_two = _processed_job(tmp_path)

    class CountingPortal(_Portal):
        def __init__(self):
            super().__init__(deck_id=7, rows=ACTIVE_ROWS)
            self.calls = 0

        def get_deck_rows(self, deck_id):
            self.calls += 1
            return super().get_deck_rows(deck_id)

    portal = CountingPortal()

    first = diff_runner.compute_diff(portal, job_one)
    second = diff_runner.compute_diff(portal, job_two)

    assert portal.calls == 1
    assert not first["counts"].get("unavailable")
    assert not second["counts"].get("unavailable")


def test_active_rows_persist_on_disk_across_memory_clear(tmp_path):
    job_one = _processed_job(tmp_path)
    job_two = _processed_job(tmp_path)

    class CountingPortal(_Portal):
        def __init__(self):
            super().__init__(deck_id=7, rows=ACTIVE_ROWS)
            self.calls = 0

        def get_deck_rows(self, deck_id):
            self.calls += 1
            return super().get_deck_rows(deck_id)

    portal = CountingPortal()
    diff_runner.compute_diff(portal, job_one)
    assert portal.calls == 1
    assert list(pathlib.Path(config.DIFF_CACHE_DIR).glob("rows-*.json.gz"))

    diff_runner.clear_cache()
    diff_runner.compute_diff(portal, job_two)

    assert portal.calls == 1


def test_expired_disk_cache_is_refetched(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DIFF_CACHE_SECONDS", 60)
    job_one = _processed_job(tmp_path)
    job_two = _processed_job(tmp_path)

    class CountingPortal(_Portal):
        def __init__(self):
            super().__init__(deck_id=7, rows=ACTIVE_ROWS)
            self.calls = 0

        def get_deck_rows(self, deck_id):
            self.calls += 1
            return super().get_deck_rows(deck_id)

    portal = CountingPortal()
    diff_runner.compute_diff(portal, job_one)
    cache_file = next(pathlib.Path(config.DIFF_CACHE_DIR).glob("rows-*.json.gz"))
    old = time.time() - 120
    os.utime(cache_file, (old, old))
    diff_runner.clear_cache()

    diff_runner.compute_diff(portal, job_two)

    assert portal.calls == 2


def test_cached_rows_are_invalidated_when_the_deck_rate_count_changes(tmp_path):
    job_one = _processed_job(tmp_path)
    job_two = _processed_job(tmp_path)

    class CountingPortal(_Portal):
        def __init__(self):
            super().__init__(deck_id=7, rows=ACTIVE_ROWS)
            self.calls = 0
            self.reported = len(ACTIVE_ROWS)

        def get_deck_rows(self, deck_id):
            self.calls += 1
            return super().get_deck_rows(deck_id)

        def get_deck_row_count(self, deck_id):
            return self.reported

    portal = CountingPortal()
    diff_runner.compute_diff(portal, job_one)
    assert portal.calls == 1
    diff_runner.clear_cache()
    portal.reported = len(ACTIVE_ROWS) + 5

    diff_runner.compute_diff(portal, job_two)

    assert portal.calls == 2


def test_corrupt_disk_cache_is_ignored_and_refetched(tmp_path):
    job_one = _processed_job(tmp_path)
    job_two = _processed_job(tmp_path)

    class CountingPortal(_Portal):
        def __init__(self):
            super().__init__(deck_id=7, rows=ACTIVE_ROWS)
            self.calls = 0

        def get_deck_rows(self, deck_id):
            self.calls += 1
            return super().get_deck_rows(deck_id)

    portal = CountingPortal()
    diff_runner.compute_diff(portal, job_one)
    cache_file = next(pathlib.Path(config.DIFF_CACHE_DIR).glob("rows-*.json.gz"))
    cache_file.write_text("not gzip", encoding="utf-8")
    diff_runner.clear_cache()

    diff_runner.compute_diff(portal, job_two)

    assert portal.calls == 2


def test_cache_converted_deck_warms_active_deck_rows(tmp_path):
    source = _processed_job(tmp_path)
    converted = [f["path"] for f in jobs.list_files(source) if f["role"] == "converted"]
    diff_runner.cache_converted_deck(999, converted)

    assert list(pathlib.Path(config.DIFF_CACHE_DIR).glob("rows-*.json.gz"))
    target = _processed_job(tmp_path)

    class WarmPortal(_Portal):
        def __init__(self):
            super().__init__(deck_id=999, rows=[])
            self.calls = 0

        def get_deck_rows(self, deck_id):
            self.calls += 1
            raise AssertionError("warm cache should avoid the active-deck fetch")

    diff_runner.clear_cache()
    portal = WarmPortal()
    summary = diff_runner.compute_diff(portal, target)

    assert portal.calls == 0
    assert summary["counts"]["unchanged"] == 4


def test_deck_signature_change_invalidates_cached_rows(tmp_path):
    job_one = _processed_job(tmp_path)
    job_two = _processed_job(tmp_path)

    class DeckPortal(_Portal):
        def __init__(self):
            super().__init__(deck_id=7, rows=ACTIVE_ROWS)
            self.calls = 0
            self.updated = "v1"

        def get_deck_rows(self, deck_id):
            self.calls += 1
            return super().get_deck_rows(deck_id)

        def get_deck(self, deck_id):
            return {"id": deck_id, "rate_count": len(self.rows),
                    "updated_at": self.updated}

    portal = DeckPortal()
    diff_runner.compute_diff(portal, job_one)
    assert portal.calls == 1
    diff_runner.clear_cache()
    portal.updated = "v2"

    diff_runner.compute_diff(portal, job_two)
    assert portal.calls == 2
    diff_runner.clear_cache()

    diff_runner.compute_diff(portal, job_two)
    assert portal.calls == 2


def test_compute_diff_reports_progress(tmp_path):
    job_id = _processed_job(tmp_path)
    portal = _Portal(deck_id=7, rows=ACTIVE_ROWS)
    seen = []

    summary = diff_runner.compute_diff(portal, job_id, progress=seen.append)

    assert not summary["counts"].get("unavailable")
    assert len(ACTIVE_ROWS) in seen


def test_diff_cache_can_be_disabled(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DIFF_CACHE_SECONDS", 0)
    job_id = _processed_job(tmp_path)

    class CountingPortal(_Portal):
        def __init__(self):
            super().__init__(deck_id=7, rows=ACTIVE_ROWS)
            self.calls = 0

        def get_deck_rows(self, deck_id):
            self.calls += 1
            return super().get_deck_rows(deck_id)

    portal = CountingPortal()
    diff_runner.compute_diff(portal, job_id)
    diff_runner.compute_diff(portal, job_id)

    assert portal.calls == 2


def test_diff_is_not_saved_when_the_job_changed_during_fetch(tmp_path):
    job_id = _processed_job(tmp_path)
    jobs.transition(job_id, "failed", action="rejected", failure_reason="changed")
    portal = _Portal(deck_id=7, rows=ACTIVE_ROWS)

    summary = diff_runner.compute_diff(portal, job_id)

    assert summary["stale"] is True
    assert jobs.get_diff_summary(job_id) is None


def test_unavailable_summary_counts_attempts(tmp_path):
    job_id = _processed_job(tmp_path)
    portal = _Portal(error="429 rate limit")

    first = diff_runner.compute_diff(portal, job_id)
    second = diff_runner.compute_diff(portal, job_id)

    assert first["counts"]["unavailable"] is True
    assert first["counts"]["attempts"] == 1
    assert second["counts"]["attempts"] == 2


def test_compute_diff_counts_rates_terms_and_averages(tmp_path):
    job_id = _processed_job(tmp_path)
    portal = _Portal(deck_id=7, rows=ACTIVE_ROWS)

    summary = diff_runner.compute_diff(portal, job_id, now="2026-12-15T12:00:00Z")

    assert summary["active_deck_id"] == 7
    counts = summary["counts"]
    assert counts["new"] == 1 and counts["removed"] == 1
    assert counts["increase"] == 1 and counts["decrease"] == 1
    assert counts["unchanged"] == 1 and counts["terms_changed"] == 1
    assert counts["prefix_count"] == 4 and counts["active_prefix_count"] == 4
    assert summary["billing_terms_changed"] == 1
    assert summary["avg_change_pct"]["inter_rate"] == "16.67"

    rows = {row["prefix"]: row for row in jobs.list_diff_rows(job_id)}
    assert rows["1201200"]["change"] == "increase"
    assert rows["1201200"]["pct_inter"] == "100.00"
    assert rows["1201200"]["old_inter"] == "0.0010"
    assert rows["1201200"]["new_inter"] == "0.0020"
    assert rows["1201201"]["change"] == "decrease"
    assert rows["1201201"]["pct_inter"] == "-50.00"
    assert rows["1201202"]["change"] == "unchanged_rate_changed_terms"
    assert rows["1201203"]["change"] == "new"
    assert rows["1201203"]["old_inter"] is None
    assert rows["1201299"]["change"] == "removed"
    assert rows["1201299"]["new_inter"] is None

    stored = jobs.get_diff_summary(job_id)
    assert stored["active_deck_id"] == 7
    assert stored["computed_at"] == "2026-12-15T12:00:00Z"
    assert stored["counts"]["increase"] == 1


def test_unreadable_active_deck_is_stored_as_unavailable(tmp_path):
    job_id = _processed_job(tmp_path)
    portal = _Portal(error="portal down")

    summary = diff_runner.compute_diff(portal, job_id)

    assert summary["counts"]["unavailable"] is True
    assert "portal down" in summary["counts"]["error"]
    stored = jobs.get_diff_summary(job_id)
    assert stored["counts"]["unavailable"] is True
    assert stored["active_deck_id"] is None
    assert jobs.list_diff_rows(job_id) == []


def test_trunk_without_an_active_deck_marks_everything_new(tmp_path):
    job_id = _processed_job(tmp_path)
    portal = _Portal(deck_id=None, rows=[])

    summary = diff_runner.compute_diff(portal, job_id)

    assert summary["active_deck_id"] is None
    assert summary["counts"]["new"] == 4
    assert summary["counts"]["removed"] == 0
    assert summary["counts"]["active_prefix_count"] == 0
    rows = jobs.list_diff_rows(job_id)
    assert all(row["change"] == "new" for row in rows)
