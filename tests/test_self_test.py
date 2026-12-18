"""End-to-end self-test: test-trunk only, scratch deck cleanup and trunk restore."""
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import dumm_e
import self_test


class FakePortal:
    def __init__(self, *, trunks=None, upload_ok=True, delete_ok=True):
        self.trunks = trunks or [{"id": 87, "name": "BTCL TNT TRUNK",
                                  "rate_deck_id": 150}]
        self.state = {int(t["id"]): t.get("rate_deck_id") for t in self.trunks}
        self.upload_ok = upload_ok
        self.delete_ok = delete_ok
        self.created = []
        self.uploads = []
        self.deleted = []
        self.assigned = []
        self.rows = {}
        self.decks = {}
        self.next_id = 901

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def list_trunks(self):
        return [dict(t) for t in self.trunks]

    def get_trunk(self, trunk_id):
        name = next((t["name"] for t in self.trunks if int(t["id"]) == int(trunk_id)), "?")
        return {"id": int(trunk_id), "name": name,
                "rate_deck_id": self.state.get(int(trunk_id))}

    def find_deck_id(self, name):
        for deck_id, deck in self.decks.items():
            if deck.get("name") == name:
                return deck_id
        return None

    def create_rate_deck(self, name, *, description="", lrn_billing=True, **_):
        deck_id = self.next_id
        self.next_id += 1
        self.decks[deck_id] = {"id": deck_id, "name": name,
                               "lrn_billing": lrn_billing}
        self.created.append(deck_id)
        return {"id": deck_id, "name": name, "reload_pushed": True}

    def upload_rate_deck(self, deck_id, path):
        text = pathlib.Path(path).read_text(encoding="utf-8")
        self.uploads.append((deck_id, text))
        if not self.upload_ok:
            return {"ok": False, "error": "switch rejected upload", "deck_id": deck_id}
        count = max(0, len(text.splitlines()) - 1)
        self.rows[deck_id] = count
        return {"ok": True, "imported": count, "errors": 0, "deck_id": deck_id}

    def get_deck_row_count(self, deck_id):
        return self.rows.get(deck_id, 0)

    def assign_rate_deck(self, trunk_id, deck_id, *, inbound=False):
        self.assigned.append((int(trunk_id), deck_id))
        self.state[int(trunk_id)] = deck_id
        return {"id": trunk_id, "rate_deck_id": deck_id}

    def delete_rate_deck(self, deck_id):
        self.deleted.append(deck_id)
        if not self.delete_ok:
            return False
        self.decks.pop(deck_id, None)
        self.rows.pop(deck_id, None)
        return True


def test_happy_path_creates_uploads_activates_restores_and_deletes():
    portal = FakePortal()

    steps = self_test.run_self_test(portal)

    assert [item["step"] for item in steps] == [
        "create scratch deck", "upload and verify", "deck row count",
        "activate scratch deck", "restore previous deck", "delete scratch deck"]
    assert all(item["status"] == "ok" for item in steps)
    assert portal.created == [901] and portal.deleted == [901]
    assert portal.state[87] == 150
    assert portal.assigned == [(87, 901), (87, 150)]
    uploaded = portal.uploads[0][1]
    assert "effective_date" in uploaded.splitlines()[0]
    assert len(uploaded.splitlines()) == 3
    assert portal.decks == {}


def test_self_test_refuses_any_trunk_other_than_the_test_trunk():
    portal = FakePortal(trunks=[{"id": 5, "name": "PRODUCTION TRUNK",
                                 "rate_deck_id": 1}])

    with pytest.raises(ValueError, match="BTCL TNT TRUNK"):
        self_test.run_self_test(portal)

    assert portal.created == [] and portal.assigned == []


def test_self_test_upload_failure_deletes_created_deck_and_leaves_trunk_alone():
    portal = FakePortal(upload_ok=False)

    with pytest.raises(self_test.SelfTestError, match="upload failed"):
        self_test.run_self_test(portal)

    assert portal.deleted == [901]
    assert portal.assigned == []
    assert portal.state[87] == 150


class StaleActivationPortal(FakePortal):
    def assign_rate_deck(self, trunk_id, deck_id, *, inbound=False):
        self.assigned.append((int(trunk_id), deck_id))
        return {"id": trunk_id, "rate_deck_id": deck_id}


def test_activation_readback_mismatch_restores_trunk_and_deletes_deck():
    portal = StaleActivationPortal()

    with pytest.raises(self_test.SelfTestError, match="activation read-back mismatch"):
        self_test.run_self_test(portal)

    assert portal.assigned == [(87, 901), (87, 150)]
    assert portal.state[87] == 150
    assert portal.deleted == [901]


class RestoreFailsPortal(FakePortal):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.assign_calls = 0

    def assign_rate_deck(self, trunk_id, deck_id, *, inbound=False):
        self.assign_calls += 1
        if self.assign_calls >= 2:
            raise RuntimeError("restore denied")
        return super().assign_rate_deck(trunk_id, deck_id, inbound=inbound)


def test_restore_failure_keeps_the_scratch_deck_for_safety():
    portal = RestoreFailsPortal()

    with pytest.raises(self_test.SelfTestError) as caught:
        self_test.run_self_test(portal)

    assert "kept scratch deck #901" in str(caught.value)
    assert portal.deleted == []
    assert portal.state[87] == 901


def test_self_test_flag_is_non_interactive_and_cli_dispatches(monkeypatch, capsys):
    args = dumm_e._parse_args(["--self-test"])
    assert args.self_test is True
    assert dumm_e._is_interactive_conversion(args) is False

    monkeypatch.setattr(dumm_e, "Portal", FakePortal)
    assert dumm_e.main(["--self-test"]) == 0
    out = capsys.readouterr().out
    assert "Self-test" in out and "scratch deck deleted" in out

    monkeypatch.setattr(dumm_e, "Portal",
                        lambda: FakePortal(trunks=[{"id": 5, "name": "OTHER",
                                                    "rate_deck_id": 1}]))
    assert dumm_e.main(["--self-test"]) == 2
