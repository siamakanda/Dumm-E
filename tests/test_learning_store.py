"""Learned header profiles and scoped tree/trunk aliases."""
import pathlib
import sqlite3
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import db
import jobs
import learning


def _seed_carrier_trunk():
    conn = db.connect()
    try:
        with conn:
            conn.execute(
                "INSERT OR IGNORE INTO carriers(id, switch_carrier_id, name)"
                " VALUES (1, '59', 'BTCL Test Carrier')")
            conn.execute(
                "INSERT OR IGNORE INTO carriers(id, switch_carrier_id, name)"
                " VALUES (2, '60', 'Other Carrier')")
            conn.execute(
                "INSERT OR REPLACE INTO trunks"
                " (id, carrier_id, name, active_deck_id, synced_at)"
                " VALUES (87, 1, 'BTCL TNT TRUNK', 203, '2026-12-15T10:00:00Z')")
    finally:
        conn.close()


def test_fingerprint_is_normalized_case_whitespace_and_underscores():
    first = learning.header_fingerprint([" Prefix ", "Inter_Rate", "INTRA  RATE"])
    second = learning.header_fingerprint(["prefix", "inter rate", "intra rate"])
    third = learning.header_fingerprint(["prefix", "inter rate", "other"])

    assert first == second
    assert first != third


def test_profile_requires_a_carrier_and_required_targets():
    with pytest.raises(ValueError, match="carrier"):
        learning.save_profile(carrier_id=None, headers=["a"], column_map={},
                              confirmed_by="admin")
    with pytest.raises(ValueError, match="missing required"):
        learning.save_profile(carrier_id=1, headers=["a"],
                              column_map={"prefix": "a"}, confirmed_by="admin")


def test_profile_lookup_is_carrier_scoped_and_toggle_disables():
    _seed_carrier_trunk()
    headers = ["ColA", "ColB", "ColC"]
    column_map = {"prefix": "ColA", "inter_rate": "ColB", "intra_rate": "ColC"}
    profile_id = learning.save_profile(carrier_id=1, headers=headers,
                                       column_map=column_map, confirmed_by="admin")

    found = learning.get_active_profile(1, headers)
    assert found["id"] == profile_id
    assert found["column_map"]["prefix"] == "ColA"
    assert learning.get_active_profile(2, headers) is None

    assert learning.set_profile_active(profile_id) is True
    assert learning.get_active_profile(1, headers) is None
    assert learning.set_profile_active(profile_id) is True
    assert learning.get_active_profile(1, headers)["id"] == profile_id


def test_saving_a_new_profile_retires_the_previous_active_one():
    _seed_carrier_trunk()
    headers = ["ColA", "ColB", "ColC"]
    first = learning.save_profile(carrier_id=1, headers=headers,
                                  column_map={"prefix": "ColA", "inter_rate": "ColB",
                                              "intra_rate": "ColC"},
                                  confirmed_by="admin")
    second = learning.save_profile(carrier_id=1, headers=headers,
                                   column_map={"prefix": "ColA", "inter_rate": "ColB",
                                               "intra_rate": "ColC"},
                                   confirmed_by="admin")

    assert learning.get_profile(first)["active"] == 0
    assert learning.get_active_profile(1, headers)["id"] == second


def test_profile_review_needed_when_source_job_failed():
    _seed_carrier_trunk()
    job_id = jobs.create_job(status="failed")
    profile_id = learning.save_profile(
        carrier_id=1, headers=["ColA", "ColB", "ColC"],
        column_map={"prefix": "ColA", "inter_rate": "ColB", "intra_rate": "ColC"},
        confirmed_by="admin", source_job_id=job_id)

    profiles = {p["id"]: p for p in learning.list_profiles()}
    assert profiles[profile_id]["review_needed"] is True
    learning.set_profile_active(profile_id, 0)
    profiles = {p["id"]: p for p in learning.list_profiles()}
    assert profiles[profile_id]["review_needed"] is False


def test_alias_requires_a_scope_and_the_schema_blocks_global_rows():
    _seed_carrier_trunk()
    with pytest.raises(ValueError, match="never global"):
        learning.save_alias(alias="BTCL", trunk_id=87, confirmed_by="admin")

    conn = db.connect()
    try:
        with pytest.raises(sqlite3.IntegrityError):
            with conn:
                conn.execute(
                    "INSERT INTO trunk_alias (alias, trunk_id, confirmed_by, confirmed_at)"
                    " VALUES ('x', 87, 'admin', '2026-12-15T00:00:00Z')")
    finally:
        conn.close()


def test_alias_normalizes_resolves_scoped_and_toggles():
    _seed_carrier_trunk()
    alias_id = learning.save_alias(alias="  BTCL  TNT ", trunk_id=87, carrier_id=1,
                                   confirmed_by="admin")
    domain_id = learning.save_alias(alias="Inbound", trunk_id=87,
                                    sender_domain="Carrier.COM", confirmed_by="admin")

    row = learning.get_alias(alias_id)
    assert row["alias"] == "btcl tnt"
    assert learning.find_alias("BTCL TNT", carrier_id=1)["trunk_id"] == 87
    assert learning.find_alias("BTCL TNT", carrier_id=2) is None
    assert learning.find_alias("BTCL TNT") is None
    assert learning.find_alias("inbound", sender_domain="carrier.com")["trunk_id"] == 87

    assert learning.set_alias_active(alias_id) is True
    assert learning.find_alias("BTCL TNT", carrier_id=1) is None
    assert learning.get_alias(domain_id)["sender_domain"] == "carrier.com"
    assert learning.set_alias_active(99999) is False
    assert learning.set_profile_active(99999) is False


def test_marking_reviewed_clears_review_needed_and_rows_for_job_summarizes():
    _seed_carrier_trunk()
    job_id = jobs.create_job(status="failed")
    profile_id = learning.save_profile(
        carrier_id=1, headers=["ColA", "ColB", "ColC"],
        column_map={"prefix": "ColA", "inter_rate": "ColB", "intra_rate": "ColC"},
        confirmed_by="admin", source_job_id=job_id)
    alias_id = learning.save_alias(alias="Alias", trunk_id=87, carrier_id=1,
                                   confirmed_by="admin", source_job_id=job_id)

    rows = learning.rows_for_job(job_id)
    assert [item["id"] for item in rows["profiles"]] == [profile_id]
    assert rows["profiles"][0]["review_needed"] is True
    assert "prefix<-ColA" in rows["profiles"][0]["summary"]
    assert [item["id"] for item in rows["aliases"]] == [alias_id]
    assert "carrier: BTCL Test Carrier" in rows["aliases"][0]["summary"]

    assert learning.mark_profile_reviewed(profile_id, actor="admin") is True
    assert learning.mark_alias_reviewed(alias_id, actor="admin") is True
    assert {p["id"]: p for p in learning.list_profiles()}[profile_id]["review_needed"] is False
    assert {a["id"]: a for a in learning.list_aliases()}[alias_id]["review_needed"] is False
    assert learning.mark_profile_reviewed(99999, actor="admin") is False
    assert learning.mark_alias_reviewed(99999, actor="admin") is False


def test_alias_review_needed_for_rolled_back_source_job():
    _seed_carrier_trunk()
    job_id = jobs.create_job(status="rolled_back")
    alias_id = learning.save_alias(alias="Alias", trunk_id=87, carrier_id=1,
                                   confirmed_by="admin", source_job_id=job_id)

    aliases = {a["id"]: a for a in learning.list_aliases()}
    assert aliases[alias_id]["review_needed"] is True
