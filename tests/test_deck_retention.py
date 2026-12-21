"""Deck retention: switch decks (Dumm-E-owned only) and local archive clearing."""
import datetime as dt
import json
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import assignments
import config
import db
import deck_ownership
import deck_retention
import jobs
import retention

UTC = dt.timezone.utc


def _seed_trunks():
    conn = db.connect()
    try:
        with conn:
            conn.execute(
                "INSERT OR IGNORE INTO carriers(id, switch_carrier_id, name)"
                " VALUES (1, '59', 'BTCL Test Carrier')")
            conn.execute(
                "INSERT OR IGNORE INTO trunks(id, carrier_id, name, active_deck_id, synced_at)"
                " VALUES (87, 1, 'BTCL TNT TRUNK', 10, '2026-12-15T10:00:00Z')")
            conn.execute(
                "INSERT OR IGNORE INTO trunks(id, carrier_id, name, active_deck_id, synced_at)"
                " VALUES (78, 1, 'Fractel CVDELUXE ACD 60s STRICT', 20,"
                " '2026-12-15T10:00:00Z')")
    finally:
        conn.close()


class FakePortal:
    def __init__(self, deck_ids):
        self.decks = [{"deck_id": i, "name": f"deck {i}"} for i in deck_ids]
        self.deleted = []
        self.trunk_state = {
            87: {"id": 87, "name": "BTCL TNT TRUNK", "rate_deck_id": 10},
            78: {"id": 78, "name": "Fractel CVDELUXE ACD 60s STRICT", "rate_deck_id": 20},
        }

    def list_decks(self):
        return list(self.decks)

    def list_trunks(self):
        return [dict(trunk) for trunk in self.trunk_state.values()]

    def delete_rate_deck(self, deck_id):
        self.deleted.append(deck_id)
        self.decks = [d for d in self.decks if d["deck_id"] != deck_id]
        return True


def _write_ledger(records):
    path = pathlib.Path(config.DECK_RESPONSES)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")


def test_plan_keeps_assigned_and_newest_four_and_skips_unmapped(tmp_path):
    _seed_trunks()
    records = []
    for i, deck_id in enumerate(range(10, 16)):
        records.append({
            "id": deck_id, "name": f"BTCL TNT 12/{10 + i:02d}/2026",
            "created_at": f"2026-12-15T1{i}:00:00Z",
        })
    records.extend([
        {"id": 20, "name": "Fractel CVDELUXE ACD 60s STRICT 12/20/2026",
         "created_at": "2026-12-15T20:00:00Z"},
        {"id": 30, "name": "Unknown Carrier 01/01/2027",
         "created_at": "2026-12-15T21:00:00Z"},
    ])
    _write_ledger(records)
    assignments.schedule(deck_id=13, deck_name="scheduled",
                         trunk_id=87, trunk_name="BTCL TNT TRUNK",
                         run_at="2026-12-20T00:00:00Z")
    portal = FakePortal(list(range(10, 16)) + [20, 30, 99])

    plan = deck_retention.plan_deck_prune(portal)

    assert [item["deck_id"] for item in plan["delete"]] == [11]
    assert 10 in plan["protected_ids"] and 13 in plan["protected_ids"]
    assert any(item["deck_id"] == 30 for item in plan["skipped"])
    assert all(item["deck_id"] != 99 for item in plan["kept"] + plan["delete"])

    result = deck_retention.apply_deck_prune(portal, plan)
    assert [item["deck_id"] for item in result["deleted"]] == [11]
    assert portal.deleted == [11]


def test_apply_refuses_a_deck_that_became_assigned_after_plan():
    _seed_trunks()
    _write_ledger([
        {"id": 10, "name": "BTCL TNT 12/10/2026", "created_at": "2026-12-15T10:00:00Z"},
        {"id": 11, "name": "BTCL TNT 12/11/2026", "created_at": "2026-12-15T11:00:00Z"},
        {"id": 12, "name": "BTCL TNT 12/12/2026", "created_at": "2026-12-15T12:00:00Z"},
        {"id": 13, "name": "BTCL TNT 12/13/2026", "created_at": "2026-12-15T13:00:00Z"},
        {"id": 14, "name": "BTCL TNT 12/14/2026", "created_at": "2026-12-15T14:00:00Z"},
        {"id": 15, "name": "BTCL TNT 12/15/2026", "created_at": "2026-12-15T15:00:00Z"},
    ])
    portal = FakePortal(list(range(10, 16)))
    plan = deck_retention.plan_deck_prune(portal)
    assert [item["deck_id"] for item in plan["delete"]] == [11]

    portal.trunk_state[87]["rate_deck_id"] = 11
    result = deck_retention.apply_deck_prune(portal, plan)

    assert result["deleted"] == []
    assert result["refused"][0]["deck_id"] == 11
    assert portal.deleted == []


def test_plan_uses_owned_deck_ledger_and_forgets_deleted_decks():
    _seed_trunks()
    conn = db.connect()
    try:
        with conn:
            for index, deck_id in enumerate(range(40, 46)):
                conn.execute(
                    "INSERT INTO owned_decks (deck_id, name, job_id, source, created_at)"
                    " VALUES (?, ?, NULL, 'dashboard', ?)",
                    (deck_id, f"BTCL TNT 12/{10 + index:02d}/2026",
                     f"2026-12-15T1{index}:00:00Z"))
    finally:
        conn.close()
    portal = FakePortal(list(range(40, 46)))

    plan = deck_retention.plan_deck_prune(portal)

    assert [item["deck_id"] for item in plan["delete"]] == [40, 41]
    result = deck_retention.apply_deck_prune(portal, plan)
    assert [item["deck_id"] for item in result["deleted"]] == [40, 41]
    assert portal.deleted == [40, 41]
    assert deck_ownership.is_owned(40) is False
    assert deck_ownership.is_owned(45) is True


def test_local_deck_cleanup_keeps_newest_four_and_active_jobs():
    _seed_trunks()
    archive = pathlib.Path(config.ARCHIVE_DIR)
    job_ids = []

    def _job(status):
        job_id = jobs.create_job(status=status, trunk_id=87)
        path = archive / "2026" / "12" / f"{job_id}.csv"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x", encoding="utf-8")
        jobs.add_file(job_id, role="original", path=str(path), sha256="x" * 64,
                      size_bytes=1, original_name=path.name)
        jobs.update_job_fields(job_id, requested_deck_name=f"deck {job_id}")
        job_ids.append(job_id)
        return job_id

    active = _job("active")                 # oldest but protected
    candidate = _job("uploaded")            # older than newest four, unprotected
    kept = [_job("uploaded") for _ in range(4)]

    plan = retention.plan_local_deck_cleanup(keep=4)
    assert [item["job_id"] for item in plan["jobs"]] == [candidate]

    dry = retention.cleanup_local_decks(keep=4, dry_run=True)
    assert dry["would_delete_jobs"] == 1
    assert (archive / "2026" / "12" / f"{candidate}.csv").exists()

    applied = retention.cleanup_local_decks(keep=4, dry_run=False)
    assert applied["deleted_files"] == [str(archive / "2026" / "12" / f"{candidate}.csv")]
    assert not (archive / "2026" / "12" / f"{candidate}.csv").exists()
    for job_id in [active, *kept]:
        assert (archive / "2026" / "12" / f"{job_id}.csv").exists()
    assert jobs.list_files(candidate) == []
    assert jobs.events_for(candidate)[-1]["action"] == "files_pruned"


def test_local_deck_cleanup_protects_draft_jobs():
    _seed_trunks()
    archive = pathlib.Path(config.ARCHIVE_DIR)
    draft_id = jobs.create_job(status="draft", trunk_id=87)
    draft_path = archive / "2026" / "12" / "draft.csv"
    draft_path.parent.mkdir(parents=True, exist_ok=True)
    draft_path.write_text("x", encoding="utf-8")
    jobs.add_file(draft_id, role="original", path=str(draft_path), sha256="d" * 64,
                  size_bytes=1, original_name="draft.csv")
    for _ in range(4):
        newer = jobs.create_job(status="uploaded", trunk_id=87)
        path = archive / "2026" / "12" / f"{newer}.csv"
        path.write_text("x", encoding="utf-8")
        jobs.add_file(newer, role="original", path=str(path), sha256="x" * 64,
                      size_bytes=1, original_name=path.name)

    plan = retention.plan_local_deck_cleanup(keep=4)
    assert plan["jobs"] == []
    retention.cleanup_local_decks(keep=4, dry_run=False)
    assert draft_path.exists()
    assert "draft" in deck_retention._NON_TERMINAL_JOB_STATUSES


def test_prune_decks_flag_is_not_a_conversion_run():
    import dumm_e
    assert dumm_e._is_interactive_conversion(
        dumm_e._parse_args(["--prune-decks"])) is False


def test_apply_refuses_a_deck_that_became_scheduled_after_plan():
    _seed_trunks()
    _write_ledger([
        {"id": 10, "name": "BTCL TNT 12/10/2026", "created_at": "2026-12-15T10:00:00Z"},
        {"id": 11, "name": "BTCL TNT 12/11/2026", "created_at": "2026-12-15T11:00:00Z"},
        {"id": 12, "name": "BTCL TNT 12/12/2026", "created_at": "2026-12-15T12:00:00Z"},
        {"id": 13, "name": "BTCL TNT 12/13/2026", "created_at": "2026-12-15T13:00:00Z"},
        {"id": 14, "name": "BTCL TNT 12/14/2026", "created_at": "2026-12-15T14:00:00Z"},
        {"id": 15, "name": "BTCL TNT 12/15/2026", "created_at": "2026-12-15T15:00:00Z"},
    ])
    portal = FakePortal(list(range(10, 16)))
    plan = deck_retention.plan_deck_prune(portal)
    assert [item["deck_id"] for item in plan["delete"]] == [11]

    assignments.schedule(deck_id=11, deck_name="BTCL TNT 12/11/2026",
                         trunk_id=87, trunk_name="BTCL TNT TRUNK",
                         run_at="2026-12-21T00:00:00Z")
    result = deck_retention.apply_deck_prune(portal, plan)

    assert result["deleted"] == []
    assert result["refused"][0]["deck_id"] == 11
    assert portal.deleted == []


def _archive_job(status, path, sha):
    job_id = jobs.create_job(status=status, trunk_id=87)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x", encoding="utf-8")
    jobs.add_file(job_id, role="original", path=str(path), sha256=sha,
                  size_bytes=1, original_name=path.name)
    return job_id


def test_local_cleanup_keeps_a_file_shared_with_another_job():
    _seed_trunks()
    archive = pathlib.Path(config.ARCHIVE_DIR) / "2026" / "12"
    shared = archive / "shared.csv"
    old_only = archive / "old.csv"
    old = _archive_job("uploaded", shared, "a" * 64)
    jobs.add_file(old, role="original", path=str(old_only), sha256="b" * 64,
                  size_bytes=1, original_name=old_only.name)
    old_only.write_text("x", encoding="utf-8")
    newer = _archive_job("uploaded", shared, "a" * 64)
    for index in range(3):
        _archive_job("uploaded", archive / f"kept-{index}.csv", str(index + 1) * 64)

    plan = retention.plan_local_deck_cleanup(keep=4)
    assert [item["job_id"] for item in plan["jobs"]] == [old]
    assert plan["jobs"][0]["files"] == [str(old_only)]

    applied = retention.cleanup_local_decks(keep=4, dry_run=False)
    assert applied["deleted_files"] == [str(old_only)]
    assert not old_only.exists()
    assert shared.exists()
    assert str(shared) in {item["path"] for item in jobs.list_files(old)}
    assert str(shared) in {item["path"] for item in jobs.list_files(newer)}


def test_local_cleanup_with_a_stale_plan_skips_a_newly_protected_job():
    _seed_trunks()
    archive = pathlib.Path(config.ARCHIVE_DIR) / "2026" / "12"
    candidate = _archive_job("uploaded", archive / "candidate.csv", "c" * 64)
    for index in range(4):
        _archive_job("uploaded", archive / f"kept-{index}.csv", str(index + 1) * 64)
    plan = retention.plan_local_deck_cleanup(keep=4)
    assert [item["job_id"] for item in plan["jobs"]] == [candidate]

    conn = db.connect()
    try:
        with conn:
            conn.execute("UPDATE jobs SET status='active' WHERE id=?", (candidate,))
    finally:
        conn.close()

    applied = retention.cleanup_local_decks(keep=4, dry_run=False, plan=plan)
    assert applied["deleted_files"] == []
    assert (archive / "candidate.csv").exists()


def test_local_cleanup_with_a_stale_plan_keeps_a_newly_shared_file():
    _seed_trunks()
    archive = pathlib.Path(config.ARCHIVE_DIR) / "2026" / "12"
    candidate = _archive_job("uploaded", archive / "candidate.csv", "c" * 64)
    for index in range(4):
        _archive_job("uploaded", archive / f"kept-{index}.csv", str(index + 1) * 64)
    plan = retention.plan_local_deck_cleanup(keep=4)
    assert [item["job_id"] for item in plan["jobs"]] == [candidate]

    late = jobs.create_job(status="uploaded", trunk_id=87)
    jobs.add_file(late, role="original", path=str(archive / "candidate.csv"),
                  sha256="c" * 64, size_bytes=1, original_name="candidate.csv")

    applied = retention.cleanup_local_decks(keep=4, dry_run=False, plan=plan)
    assert applied["deleted_files"] == []
    assert (archive / "candidate.csv").exists()
    assert str(archive / "candidate.csv") in {
        item["path"] for item in jobs.list_files(candidate)}


def test_local_cleanup_stale_plan_keeps_a_file_shared_through_a_symlink(tmp_path):
    _seed_trunks()
    archive = pathlib.Path(config.ARCHIVE_DIR) / "2026" / "12"
    candidate = _archive_job("uploaded", archive / "candidate.csv", "d" * 64)
    for index in range(4):
        _archive_job("uploaded", archive / f"kept-{index}.csv", str(index + 1) * 64)
    plan = retention.plan_local_deck_cleanup(keep=4)
    assert [item["job_id"] for item in plan["jobs"]] == [candidate]

    alias = tmp_path / "alias.csv"
    try:
        alias.symlink_to(archive / "candidate.csv")
    except OSError:
        pytest.skip("symlinks are not supported on this host")
    late = jobs.create_job(status="uploaded", trunk_id=87)
    jobs.add_file(late, role="original", path=str(alias),
                  sha256="d" * 64, size_bytes=1, original_name="alias.csv")

    applied = retention.cleanup_local_decks(keep=4, dry_run=False, plan=plan)
    assert applied["deleted_files"] == []
    assert (archive / "candidate.csv").exists()
