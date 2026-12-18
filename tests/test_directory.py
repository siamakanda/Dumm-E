"""Trunk directory sync: carrier/trunk rows and active-deck billing-cycle hints."""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import directory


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
