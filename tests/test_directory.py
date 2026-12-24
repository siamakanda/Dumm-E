"""Trunk directory sync: carrier/trunk rows and active-deck billing-cycle hints."""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import deck_ownership
import directory
import jobs


class _Portal:
    def __init__(self, deck_billing="12/6", deck_error=None):
        self.deck_billing = deck_billing
        self.deck_error = deck_error
        self.deck_calls = []

    def list_carriers(self):
        return [{"id": 59, "name": "BTCL Test Carrier"}]

    def list_trunks(self):
        return [{"id": 87, "carrier_id": 59, "name": "BTCL TNT TRUNK",
                 "rate_deck_id": 203}]

    def get_deck(self, deck_id):
        self.deck_calls.append(deck_id)
        if self.deck_error:
            raise RuntimeError(self.deck_error)
        return {"id": deck_id, "billing_cycle": self.deck_billing}


def test_sync_trunks_stores_the_active_decks_billing_cycle():
    portal = _Portal(deck_billing="6/6")

    result = directory.sync_trunks(portal, now="2026-12-15T10:00:00Z")

    trunk = directory.get_trunk(87)
    assert result["trunks"] == 1
    assert trunk["default_billing_cycle"] == "6/6"
    assert portal.deck_calls == [203]


def test_sync_trunks_keeps_the_previous_hint_when_the_deck_lookup_fails():
    directory.sync_trunks(_Portal(deck_billing="12/6"), now="2026-12-15T10:00:00Z")

    directory.sync_trunks(_Portal(deck_error="portal 500"), now="2026-12-16T10:00:00Z")

    assert directory.get_trunk(87)["default_billing_cycle"] == "12/6"


def test_sync_trunks_works_without_a_get_deck_method():
    class Minimal:
        def list_carriers(self):
            return [{"id": 59, "name": "BTCL Test Carrier"}]

        def list_trunks(self):
            return [{"id": 87, "carrier_id": 59, "name": "BTCL TNT TRUNK"}]

    directory.sync_trunks(Minimal(), now="2026-12-15T10:00:00Z")

    assert directory.get_trunk(87)["name"] == "BTCL TNT TRUNK"


def test_sync_prefers_confirmed_job_cycle_for_active_deck():
    directory.sync_trunks(_Portal(deck_billing="6/6"), now="2026-12-14T10:00:00Z")
    job_id = jobs.create_job(status="active", trunk_id=87)
    jobs.update_job_fields(job_id, switch_deck_id=203, billing_cycle="12/6",
                           billing_cycle_confirmed=1)
    deck_ownership.record(203, name="BTCL TNT 12/27/2026", job_id=job_id,
                          source="test")

    directory.sync_trunks(_Portal(deck_billing="6/6"), now="2026-12-24T10:00:00Z")

    trunk = directory.get_trunk(87)
    assert trunk["default_billing_cycle"] == "12/6"
    assert trunk["default_billing_cycle_source"] == "job"


def test_sync_uses_trunk_job_history_for_owned_deck_without_job_link():
    directory.sync_trunks(_Portal(deck_billing="6/6"), now="2026-12-14T10:00:00Z")
    job_id = jobs.create_job(status="active", trunk_id=87)
    jobs.update_job_fields(job_id, billing_cycle="12/6", billing_cycle_confirmed=1)
    deck_ownership.record(203, name="Backfilled Deck", job_id=None,
                          source="operations_backfill")

    directory.sync_trunks(_Portal(deck_billing="6/6"), now="2026-12-24T10:00:00Z")

    trunk = directory.get_trunk(87)
    assert trunk["default_billing_cycle"] == "12/6"
    assert trunk["default_billing_cycle_source"] == "job_history"


def test_sync_uses_portal_cycle_for_external_deck():
    directory.sync_trunks(_Portal(deck_billing="6/6"), now="2026-12-14T10:00:00Z")
    job_id = jobs.create_job(status="active", trunk_id=87)
    jobs.update_job_fields(job_id, billing_cycle="12/6", billing_cycle_confirmed=1)

    directory.sync_trunks(_Portal(deck_billing="6/6"), now="2026-12-24T10:00:00Z")

    trunk = directory.get_trunk(87)
    assert trunk["default_billing_cycle"] == "6/6"
    assert trunk["default_billing_cycle_source"] == "portal"


def test_record_active_deck_updates_cache_and_cycle_immediately():
    directory.sync_trunks(_Portal(deck_billing="6/6"), now="2026-12-14T10:00:00Z")
    job_id = jobs.create_job(status="active", trunk_id=87)
    jobs.update_job_fields(job_id, switch_deck_id=901, billing_cycle="12/6",
                           billing_cycle_confirmed=1)
    deck_ownership.record(901, name="BTCL TNT 01/01/2027", job_id=job_id,
                          source="dashboard")

    result = directory.record_active_deck(87, 901, now="2026-12-24T10:00:00Z")

    trunk = directory.get_trunk(87)
    assert result["default_billing_cycle"] == "12/6"
    assert trunk["active_deck_id"] == 901
    assert trunk["default_billing_cycle"] == "12/6"
    assert trunk["default_billing_cycle_source"] == "job"
    assert trunk["synced_at"] == "2026-12-24T10:00:00Z"


def test_repair_trunk_billing_cycles_fixes_legacy_portal_default():
    directory.sync_trunks(_Portal(deck_billing="6/6"), now="2026-12-15T10:00:00Z")
    assert directory.get_trunk(87)["default_billing_cycle"] == "6/6"
    job_id = jobs.create_job(status="active", trunk_id=87)
    jobs.update_job_fields(job_id, switch_deck_id=203, billing_cycle="12/6",
                           billing_cycle_confirmed=1)

    repaired = directory.repair_trunk_billing_cycles()

    trunk = directory.get_trunk(87)
    assert repaired == {"updated": 1, "trunk_ids": [87]}
    assert trunk["default_billing_cycle"] == "12/6"
    assert trunk["default_billing_cycle_source"] == "job"
