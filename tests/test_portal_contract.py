"""Read-only portal contract probe and CLI flags."""
import pathlib
import sys


sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import dumm_e
import portal_contract


class FakePortal:
    def __init__(self, *, active=250, fail_get_deck=False, rows=None):
        self.active = active
        self.fail_get_deck = fail_get_deck
        self.rows = rows if rows is not None else [
            {"prefix": "1", "inter_rate": "0.001", "intra_rate": "0.001"}]

    def list_carriers(self):
        return [{"id": 1, "name": "Carrier"}]

    def list_decks(self):
        return [{"deck_id": self.active, "name": "deck"}] if self.active else []

    def list_trunks(self):
        return [{"id": 87, "name": "BTCL TNT TRUNK", "rate_deck_id": self.active}]

    def get_trunk(self, trunk_id):
        return {"id": trunk_id, "name": "BTCL TNT TRUNK", "rate_deck_id": self.active}

    def get_trunk_active_deck_id(self, trunk_id):
        return self.active

    def get_deck(self, deck_id):
        if self.fail_get_deck:
            raise RuntimeError("deck lookup failed")
        return {"id": deck_id, "name": "deck", "rate_count": 1, "enabled": True}

    def get_deck_row_count(self, deck_id):
        return 1

    def get_deck_rows(self, deck_id):
        return self.rows


def test_probe_passes_metadata_and_export_checks():
    report = portal_contract.probe(
        FakePortal(), trunk_name="BTCL TNT", include_export=True)

    assert report["ok"] is True
    assert report["trunk_id"] == 87 and report["deck_id"] == 250
    names = {check["name"] for check in report["checks"]}
    assert {"list_carriers", "list_trunks", "get_trunk", "get_deck",
            "get_deck_row_count", "get_deck_rows", "rows_shape"} <= names


def test_probe_reports_contract_failure_without_raising():
    report = portal_contract.probe(FakePortal(fail_get_deck=True))

    assert report["ok"] is False
    failed = [check["name"] for check in report["checks"] if not check["ok"]]
    assert "get_deck" in failed


def test_probe_rejects_rows_shape_mismatch():
    report = portal_contract.probe(
        FakePortal(rows=[{"wrong": "shape"}]), include_export=True)

    assert report["ok"] is False
    assert any(check["name"] == "rows_shape" and not check["ok"]
               for check in report["checks"])


def test_probe_missing_trunk_filter_fails():
    report = portal_contract.probe(FakePortal(), trunk_name="NO SUCH TRUNK")

    assert report["ok"] is False
    assert any(check["name"] == "select_trunk" and not check["ok"]
               for check in report["checks"])


def test_probe_without_active_deck_skips_deck_checks():
    report = portal_contract.probe(FakePortal(active=None))

    assert report["ok"] is True
    assert report["deck_id"] is None
    assert any(check["name"] == "active_deck" and not check["required"]
               for check in report["checks"])


def test_check_portal_cli_flags_are_not_interactive_conversion():
    args = dumm_e._parse_args(["--check-portal", "--check-portal-export"])
    assert args.check_portal is True and args.check_portal_export is True
    assert dumm_e._is_interactive_conversion(args) is False


def test_check_portal_cli_prints_checks(monkeypatch, capsys):
    class _CM:
        def __enter__(self):
            return object()

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(dumm_e, "Portal", lambda: _CM())
    monkeypatch.setattr(portal_contract, "probe", lambda portal, **kwargs: {
        "ok": True, "trunk_id": 87, "deck_id": 250,
        "checks": [{"name": "list_trunks", "ok": True, "detail": "1 trunk(s)"}],
    })

    assert dumm_e.main(["--check-portal"]) == 0
    out = capsys.readouterr().out
    assert "[OK] list_trunks: 1 trunk(s)" in out
    assert "portal contract: ok" in out


def test_probe_reports_structured_failure_kind():
    from portal import PortalContractError

    class BrokenPortal(FakePortal):
        def get_trunk(self, trunk_id):
            raise PortalContractError(
                "get trunk 87 failed (404): not found", action="get trunk 87",
                method="GET", path="carrier-trunks/87", status=404,
                kind="endpoint_moved")

    report = portal_contract.probe(BrokenPortal())

    assert report["ok"] is False
    check = next(item for item in report["checks"] if item["name"] == "get_trunk")
    assert check["ok"] is False
    assert check["kind"] == "endpoint_moved"
    assert check["status"] == 404
    assert check["method"] == "GET"
    assert check["endpoint"] == "carrier-trunks/87"
    assert "endpoint moved" in check["kind_label"]


def test_probe_checks_rates_sample_when_supported():
    class WithRates(FakePortal):
        def probe_rates(self, deck_id, *, limit=1):
            return "1 rate(s)"

    report = portal_contract.probe(WithRates())

    assert report["ok"] is True
    check = next(item for item in report["checks"] if item["name"] == "rates_sample")
    assert check["ok"] is True
    assert check["endpoint"] == "rate-decks/250/rates"
    assert check["method"] == "GET"


def test_probe_deck_shape_requires_contract_fields():
    class ThinDeck(FakePortal):
        def get_deck(self, deck_id):
            return {"id": deck_id, "name": "deck"}

    report = portal_contract.probe(ThinDeck())

    assert report["ok"] is False
    check = next(item for item in report["checks"] if item["name"] == "deck_shape")
    assert check["ok"] is False
    assert check["kind"] == "schema"
    assert "rate_count" in check["detail"]


def test_probe_export_shape_is_labelled_as_post():
    report = portal_contract.probe(FakePortal(), include_export=True)
    check = next(item for item in report["checks"] if item["name"] == "rows_shape")
    assert check["ok"] is True
    assert check["method"] == "POST"
    assert check["endpoint"] == "rate-decks/250/rates/export"
