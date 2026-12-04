"""Creating the deck, uploading onto it, and the safety rules around both."""
import json
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import config
from domain import Conversion
from publish import publish, store_response
from ui import console


def setup_function():
    """Assertions check wording, so pin plain ASCII with no colour codes."""
    console.configure(unicode=False, color=False)


def teardown_function():
    console.configure(unicode=None, color=None)


class FakePortal:
    """Records writes; every behaviour can be overridden per test."""

    def __init__(self, existing=None, upload_ok=True, delete_ok=True):
        self.existing = existing
        self.upload_ok = upload_ok
        self.delete_ok = delete_ok
        self.created = []
        self.uploaded = []
        self.deleted = []

    def find_deck_id(self, name):
        return self.existing

    def create_rate_deck(self, name, *, description="", lrn_billing=True, **_):
        self.created.append({"name": name, "description": description, "lrn": lrn_billing})
        return {"id": 199, "name": name, "reload_pushed": True}

    def upload_rate_deck(self, deck_id, path):
        self.uploaded.append((deck_id, pathlib.Path(path).name))
        return ({"ok": True, "imported": 7, "errors": 0} if self.upload_ok
                else {"ok": False, "error": "boom"})

    def delete_rate_deck(self, deck_id):
        self.deleted.append(deck_id)
        return self.delete_ok


def conversion(tmp_path, names=("a.converted.csv",), **overrides):
    paths = []
    for name in names:
        path = tmp_path / name
        path.write_text("prefix\n", encoding="utf-8")
        paths.append(path)
    base = dict(written_paths=paths, issues=[], rows=1, merged=False, effective_date="2026-11-14")
    base.update(overrides)
    return Conversion(**base)


def answer(value):
    return lambda _question: value


def run(portal, conv, reply="r"):
    result = publish(portal, deck_name="BTCL TNT 11/14/2026", carrier_name="BTCL",
                     trunk_name="BTCL TNT TRUNK", conversion=conv, ask=answer(reply))
    return result.exit_code


# --- create -----------------------------------------------------------------

def test_creates_the_deck_with_lrn_billing_and_uploads(tmp_path, capsys):
    portal = FakePortal()

    code = run(portal, conversion(tmp_path))

    assert code == 0
    assert portal.created == [{"name": "BTCL TNT 11/14/2026", "description": "BTCL", "lrn": True}]
    assert portal.uploaded == [(199, "a.converted.csv")]
    out = capsys.readouterr().out
    assert "created deck 199" in out
    assert "7 rates" in out
    assert "done" in out


def test_description_falls_back_to_the_trunk_name(tmp_path):
    portal = FakePortal()

    publish(portal, deck_name="D", carrier_name="", trunk_name="BTCL TNT TRUNK",
            conversion=conversion(tmp_path), ask=answer("r"))

    assert portal.created[0]["description"] == "BTCL TNT TRUNK"


def test_creation_response_is_appended_to_the_audit_log(tmp_path):
    run(FakePortal(), conversion(tmp_path))

    lines = config.DECK_RESPONSES.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["id"] == 199


def test_store_response_appends_rather_than_overwrites():
    store_response({"id": 1})
    store_response({"id": 2})

    lines = config.DECK_RESPONSES.read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["id"] for line in lines] == [1, 2]


def test_every_file_is_uploaded_in_order(tmp_path):
    portal = FakePortal()

    run(portal, conversion(tmp_path, names=("one.csv", "two.csv", "three.csv")))

    assert [name for _, name in portal.uploaded] == ["one.csv", "two.csv", "three.csv"]


# --- reuse or abort --------------------------------------------------------

def test_reuse_uploads_into_the_existing_deck_without_creating(tmp_path, capsys):
    portal = FakePortal(existing=42)

    code = run(portal, conversion(tmp_path), reply="r")

    assert code == 0
    assert portal.created == []
    assert portal.uploaded == [(42, "a.converted.csv")]
    assert "already exists (id 42)" in capsys.readouterr().out


def test_reuse_accepts_the_word_reuse(tmp_path):
    portal = FakePortal(existing=42)

    assert run(portal, conversion(tmp_path), reply="reuse") == 0
    assert portal.created == []


def test_abort_creates_and_uploads_nothing(tmp_path, capsys):
    portal = FakePortal(existing=42)

    code = run(portal, conversion(tmp_path), reply="a")

    assert code == 0
    assert portal.created == [] and portal.uploaded == [] and portal.deleted == []
    assert "aborted - no duplicate deck created" in capsys.readouterr().out


def test_prompt_offers_the_file_count(tmp_path):
    asked = []
    portal = FakePortal(existing=42)

    publish(portal, deck_name="D", carrier_name="C", trunk_name="T",
            conversion=conversion(tmp_path, names=("one.csv", "two.csv")),
            ask=lambda question: asked.append(question) or "a")

    assert "upload 2 file(s) into it (r) or abort (a)?" in asked


# --- upload failure --------------------------------------------------------

def test_upload_failure_returns_one_and_names_the_reason(tmp_path, capsys):
    portal = FakePortal(upload_ok=False)

    code = run(portal, conversion(tmp_path))

    assert code == 1
    out = capsys.readouterr().out
    assert "FAILED: boom" in out
    assert "1 upload failure" in out


def test_upload_failure_deletes_a_deck_created_this_run(tmp_path, capsys):
    portal = FakePortal(upload_ok=False)

    run(portal, conversion(tmp_path))

    assert portal.deleted == [199]
    assert "removed the empty deck 199" in capsys.readouterr().out


def test_upload_failure_leaves_a_reused_deck_alone(tmp_path):
    portal = FakePortal(existing=42, upload_ok=False)

    run(portal, conversion(tmp_path), reply="r")

    assert portal.deleted == []


def test_orphan_warning_when_the_deck_could_not_be_deleted(tmp_path, capsys):
    portal = FakePortal(upload_ok=False, delete_ok=False)

    run(portal, conversion(tmp_path))

    assert "was created but is empty" in capsys.readouterr().err


def test_orphan_removal_error_is_a_warning_not_a_crash(tmp_path, capsys, monkeypatch):
    portal = FakePortal(upload_ok=False)

    def explode(_deck_id):
        raise RuntimeError("portal down")

    monkeypatch.setattr(portal, "delete_rate_deck", explode)

    assert run(portal, conversion(tmp_path)) == 1
    err = capsys.readouterr().err
    assert "could not be removed" in err and "portal down" in err


# --- nothing to publish ----------------------------------------------------

def test_no_written_files_publishes_nothing(tmp_path):
    portal = FakePortal()

    code = run(portal, Conversion())

    assert code == 1
    assert portal.created == [] and portal.uploaded == []


def test_publish_returns_the_deck_id_for_assignment(tmp_path):
    result = publish(FakePortal(), deck_name="D", carrier_name="C", trunk_name="T",
                     conversion=conversion(tmp_path), ask=answer("r"))

    assert (result.exit_code, result.deck_id, result.created) == (0, 199, True)


def test_existing_deck_uses_selector_when_available(tmp_path):
    class _SelectAsk:
        def __init__(self, reply):
            self.reply = reply
            self.options = None

        def __call__(self, _q):
            raise AssertionError("expected select() to be called")

        def select(self, _question, options, **_):
            self.options = list(options)
            return self.reply

    portal = FakePortal(existing=42)
    ask_reuse = _SelectAsk("Reuse existing deck")
    res_reuse = publish(portal, deck_name="D", carrier_name="C", trunk_name="T",
                        conversion=conversion(tmp_path), ask=ask_reuse)
    assert res_reuse.exit_code == 0
    assert portal.uploaded == [(42, "a.converted.csv")]
    assert ask_reuse.options == ["Reuse existing deck", "Abort"]

    portal_abort = FakePortal(existing=42)
    res_abort = publish(portal_abort, deck_name="D", carrier_name="C", trunk_name="T",
                        conversion=conversion(tmp_path), ask=_SelectAsk("Abort"))
    assert res_abort.exit_code == 0
    assert portal_abort.uploaded == []
