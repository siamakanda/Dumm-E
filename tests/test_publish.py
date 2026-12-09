"""Creating the deck, uploading onto it, and the safety rules around both."""
import csv
import json
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import config
from domain import Conversion
from publish import _count_rows, publish, store_response
from validator import Issue
from ui import console

import dumm_e


def setup_function():
    """Assertions check wording, so pin plain ASCII with no colour codes."""
    console.configure(unicode=False, color=False)


def teardown_function():
    console.configure(unicode=None, color=None)


class FakePortal:
    """Records writes; every behaviour can be overridden per test."""

    def __init__(self, existing=None, upload_ok=True, delete_ok=True, rate_count=0):
        self.existing = existing
        self.upload_ok = upload_ok
        self.delete_ok = delete_ok
        self.rate_count = rate_count
        self.created = []
        self.uploaded = []
        self.deleted = []

    def find_deck_id(self, name):
        return self.existing

    def get_deck(self, deck_id):
        return {"id": deck_id, "enabled": True, "rate_count": self.rate_count}

    def create_rate_deck(self, name, *, description="", lrn_billing=True, **_):
        self.created.append({"name": name, "description": description, "lrn": lrn_billing})
        return {"id": 199, "name": name, "reload_pushed": True}

    def upload_rate_deck(self, deck_id, path):
        self.uploaded.append((deck_id, pathlib.Path(path).name))
        if not self.upload_ok:
            return {"ok": False, "error": "boom"}
        # Echo the rows actually in the file, so the count check is exercised honestly.
        return {"ok": True, "imported": _data_rows(path), "errors": 0}

    def delete_rate_deck(self, deck_id):
        self.deleted.append(deck_id)
        return self.delete_ok


def _data_rows(path):
    """Data records in a written CSV (header excluded) - what the fake switch 'imports'.

    Counted with ``csv.reader``, not by newlines, so a test using a quoted newline exercises the
    real behaviour rather than agreeing with a wrong count on both sides.
    """
    import csv

    with open(path, encoding="utf-8", newline="") as handle:
        return max(0, sum(1 for _ in csv.reader(handle)) - 1)


def conversion(tmp_path, names=("a.converted.csv",), rows=1, **overrides):
    """A Conversion whose files really contain ``rows`` data rows."""
    paths = []
    body = "prefix,destination\n" + "1201200,NANPA\n" * rows
    for name in names:
        path = tmp_path / name
        path.write_text(body, encoding="utf-8")
        paths.append(path)
    base = dict(written_paths=paths, issues=[], rows=rows * len(paths), merged=False,
                effective_date="2026-11-14")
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

    code = run(portal, conversion(tmp_path, rows=7))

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


def test_store_response_records_when_the_deck_was_created():
    store_response({"id": 1})

    record = json.loads(config.DECK_RESPONSES.read_text(encoding="utf-8").splitlines()[0])
    assert record["created_at"].endswith("Z")
    assert len(record["created_at"]) == 20


def test_store_response_survives_an_unwritable_audit_log(monkeypatch, capsys):
    """The deck exists on the switch; a local disk error must not crash the run."""
    monkeypatch.setattr(config, "append_jsonl",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))

    store_response({"id": 1})

    assert "could not record" in capsys.readouterr().out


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


def test_reusing_a_non_empty_deck_warns_about_duplicate_rows(tmp_path, capsys):
    portal = FakePortal(existing=42, rate_count=100)

    code = run(portal, conversion(tmp_path), reply="r")

    assert code == 0
    assert portal.created == []
    out = capsys.readouterr().out
    assert "already holds 100" in out
    assert "duplicate" in out


def test_reusing_a_non_empty_deck_can_be_aborted(tmp_path):
    portal = FakePortal(existing=42, rate_count=100)

    code = run(portal, conversion(tmp_path), reply="a")

    assert code == 0
    assert portal.created == [] and portal.uploaded == []


def test_non_interactive_reuse_of_a_non_empty_deck_aborts(tmp_path, capsys):
    from domain import MissingInput

    def no_human(_question):
        raise MissingInput("not interactive")

    portal = FakePortal(existing=42, rate_count=100)
    result = publish(portal, deck_name="D", carrier_name="C", trunk_name="T",
                     conversion=conversion(tmp_path), ask=no_human)

    assert result.exit_code == 0
    assert portal.created == [] and portal.uploaded == []
    assert "nobody can confirm" in capsys.readouterr().out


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

    assert "reuse deck 42 for 2 file(s)? (r)euse / (a)bort" in asked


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


def test_orphan_cleanup_keeps_a_deck_that_already_has_rates(tmp_path, capsys):
    """A failed-looking upload may have committed rows; never delete that evidence."""
    portal = FakePortal(upload_ok=False, rate_count=5)

    run(portal, conversion(tmp_path))

    assert portal.deleted == []
    assert "already holds rates" in capsys.readouterr().out


def test_upload_failure_leaves_a_reused_deck_alone(tmp_path):
    portal = FakePortal(existing=42, upload_ok=False)

    run(portal, conversion(tmp_path), reply="r")

    assert portal.deleted == []


def test_a_later_file_failure_keeps_a_created_deck_with_landed_rows(tmp_path, monkeypatch, capsys):
    """Deleting the deck would destroy the first file's rates and the evidence of the failure."""
    portal = FakePortal()

    def upload(deck_id, path):
        if pathlib.Path(path).name == "two.converted.csv":
            return {"ok": False, "error": "boom"}
        return {"ok": True, "imported": _data_rows(path), "errors": 0}

    monkeypatch.setattr(portal, "upload_rate_deck", upload)
    result = publish(
        portal, deck_name="D", carrier_name="C", trunk_name="T",
        conversion=conversion(tmp_path, names=("one.converted.csv", "two.converted.csv")),
        ask=answer("r"),
    )

    assert result.exit_code == 1
    assert result.partial is True
    assert portal.deleted == []
    assert "was kept" in capsys.readouterr().out


def test_a_multi_file_failure_with_no_rows_landed_deletes_the_deck(tmp_path, monkeypatch):
    portal = FakePortal()
    monkeypatch.setattr(portal, "upload_rate_deck",
                        lambda deck_id, path: {"ok": False, "error": "boom"})

    result = publish(
        portal, deck_name="D", carrier_name="C", trunk_name="T",
        conversion=conversion(tmp_path, names=("one.converted.csv", "two.converted.csv")),
        ask=answer("r"),
    )

    assert result.exit_code == 1
    assert result.partial is False
    assert portal.deleted == [199]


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
    ask_reuse = _SelectAsk("Reuse it")
    res_reuse = publish(portal, deck_name="D", carrier_name="C", trunk_name="T",
                        conversion=conversion(tmp_path), ask=ask_reuse)
    assert res_reuse.exit_code == 0
    assert portal.uploaded == [(42, "a.converted.csv")]
    assert ask_reuse.options == ["Reuse it", "Abort"]

    portal_abort = FakePortal(existing=42)
    res_abort = publish(portal_abort, deck_name="D", carrier_name="C", trunk_name="T",
                        conversion=conversion(tmp_path), ask=_SelectAsk("Abort"))
    assert res_abort.exit_code == 0
    assert portal_abort.uploaded == []

# --- verifying the import actually landed ----------------------------------
#
# `errors == 0` alone is not proof of a full import: a switch that quietly drops rows still
# reports success. A deck is billed from, so a short deck bills wrongly and must not pass.

class ShortPortal(FakePortal):
    """Reports success but imports fewer rates than were sent."""

    def __init__(self, shortfall=5, errors=0, **kwargs):
        super().__init__(**kwargs)
        self.shortfall = shortfall
        self.errors = errors

    def upload_rate_deck(self, deck_id, path):
        self.uploaded.append((deck_id, pathlib.Path(path).name))
        return {"ok": True, "imported": max(0, _data_rows(path) - self.shortfall),
                "errors": self.errors}


def test_a_short_import_is_a_failure_not_a_success(tmp_path, capsys):
    portal = ShortPortal()

    code = run(portal, conversion(tmp_path, rows=100))

    assert code == 1
    out = capsys.readouterr().out
    assert "sent 100 rates but the switch imported 95" in out
    assert "done" not in out


def test_a_short_import_keeps_the_deck_as_evidence(tmp_path, capsys):
    """The deck is not empty - deleting it would destroy the evidence of a partial import."""
    portal = ShortPortal()

    run(portal, conversion(tmp_path, rows=50))

    assert portal.deleted == []
    assert "nothing was archived" in capsys.readouterr().out


def test_publish_reports_partial_on_the_result(tmp_path):
    result = publish(ShortPortal(), deck_name="D", carrier_name="C", trunk_name="T",
                     conversion=conversion(tmp_path, rows=10), ask=answer("r"))

    assert result.partial is True
    assert result.exit_code == 1
    assert result.deck_id == 199


def test_rejected_rates_count_as_a_partial_import(tmp_path, capsys):
    """Even a matching count plus `errors > 0` means rows were dropped."""
    portal = ShortPortal(shortfall=0, errors=3)

    code = run(portal, conversion(tmp_path, rows=10))

    assert code == 1
    assert "3 rate(s) rejected" in capsys.readouterr().out


def test_an_exact_count_is_still_a_success(tmp_path, capsys):
    """The check must not fire on a faithful import, or every run would look broken."""
    code = run(FakePortal(), conversion(tmp_path, rows=250))

    assert code == 0
    out = capsys.readouterr().out
    assert "250 rates" in out
    assert "done" in out


def test_count_rows_matches_the_file(tmp_path):
    from publish import _count_rows

    assert _count_rows(conversion(tmp_path, rows=42).written_paths[0]) == 42


def test_count_rows_of_a_header_only_file_is_zero(tmp_path):
    from publish import _count_rows

    path = tmp_path / "empty.csv"
    path.write_text("prefix,destination\n", encoding="utf-8")

    assert _count_rows(path) == 0


def test_count_rows_of_a_missing_file_is_none(tmp_path):
    """An unreadable count must not raise a false mismatch."""
    from publish import _count_rows

    assert _count_rows(tmp_path / "gone.csv") is None


def test_an_unreadable_count_trusts_the_switch(tmp_path, capsys):
    """If we cannot count the file, do not invent a mismatch from a guess."""
    class NoCount:
        def find_deck_id(self, _name):
            return None

        def create_rate_deck(self, name, **_):
            return {"id": 199, "name": name, "reload_pushed": True}

        def upload_rate_deck(self, deck_id, path):
            return {"ok": True, "imported": 1234, "errors": 0}

    conv = conversion(tmp_path, rows=5)
    conv.written_paths = [tmp_path / "vanished.csv"]      # count will be None

    code = run(NoCount(), conv)

    assert code == 0
    assert "1,234 rates" in capsys.readouterr().out


def test_every_file_is_checked_not_just_the_first(tmp_path, capsys):
    portal = ShortPortal()
    conv = conversion(tmp_path, names=("a.converted.csv", "b.converted.csv"), rows=20)

    code = run(portal, conv)

    assert code == 1
    assert capsys.readouterr().out.count("the switch imported") == 2


# --- counting records, not newlines -----------------------------------------
#
# A quoted field may legally contain a newline ("NANPA\nNORTH" appears in real carrier
# destination names). That is one record spanning two lines, so counting lines over-counts and
# fails a perfectly good upload with a false mismatch.

@pytest.mark.parametrize("label,body,expected", [
    ("plain", "prefix,destination\n1201200,NANPA\n1201201,NANPA\n", 2),
    ("newline in a field", 'prefix,destination\n1201200,"NANPA\nNORTH"\n', 1),
    ("two rows, one wrapping", 'prefix,destination\n1,a\n2,"b\nc"\n', 2),
    ("comma in a field", 'prefix,destination\n1201200,"NANPA, NORTH"\n', 1),
    ("escaped quotes", 'prefix,destination\n1201200,"NANPA ""X"""\n', 1),
    ("CRLF", "prefix,destination\r\n1201200,NANPA\r\n1201201,NANPA\r\n", 2),
    ("trailing blank line", "prefix,destination\n1201200,NANPA\n\n", 1),
    ("header only", "prefix,destination\n", 0),
    ("empty file", "", 0),
])
def test_count_rows_counts_records_not_lines(tmp_path, label, body, expected):
    path = tmp_path / f"{label.replace(' ', '_')}.csv"
    path.write_text(body, encoding="utf-8", newline="")

    assert _count_rows(path) == expected


def test_count_rows_of_a_malformed_file_stands_down(tmp_path):
    """A csv.Error must not crash the upload the check exists to protect."""
    import publish as publish_module

    class Boom:
        def __init__(self, *_a, **_k):
            raise csv.Error("nul byte")

    path = _write_csv(tmp_path, "malformed.csv", "prefix\n1\n")
    original = publish_module.csv.reader
    publish_module.csv.reader = Boom
    try:
        assert _count_rows(path) is None
    finally:
        publish_module.csv.reader = original


def _write_csv(tmp_path, name, body):
    path = tmp_path / name
    path.write_text(body, encoding="utf-8", newline="")
    return path


def _conversion_of(path, rows):
    return Conversion(written_paths=[path], issues=[], rows=rows, merged=False,
                      effective_date="2026-11-14")


def test_a_quoted_newline_does_not_fail_a_good_upload(tmp_path, capsys):
    """The regression that matters: a real upload of such a file must pass end to end."""
    path = _write_csv(tmp_path, "wrapped.converted.csv",
                      'prefix,destination\n1201200,"NANPA\nNORTH"\n')

    result = publish(FakePortal(), deck_name="D", carrier_name="C", trunk_name="T",
                     conversion=_conversion_of(path, rows=1), ask=answer("r"))

    assert result.exit_code == 0
    assert result.partial is False
    assert "imported fewer rates" not in capsys.readouterr().out


def test_a_two_row_file_with_one_wrapping_row_passes(tmp_path):
    path = _write_csv(tmp_path, "two.converted.csv", 'prefix,destination\n1,a\n2,"b\nc"\n')

    result = publish(FakePortal(), deck_name="D", carrier_name="C", trunk_name="T",
                     conversion=_conversion_of(path, rows=2), ask=answer("r"))

    assert result.exit_code == 0
    assert result.partial is False


# --- reload_pushed: is the change actually live? ---------------------------
#
# The switch accepts a deck/assignment and separately reports whether it pushed a reload. Without
# that push the change is stored but not in effect, so every surface would say "done" while the
# old rates keep billing. Only an explicit False warns - absent means "we do not know".

_ABSENT = object()


class ReloadPortal(FakePortal):
    """Creates the deck with a chosen ``reload_pushed`` value (or omits the field)."""

    def __init__(self, reload_pushed, **kwargs):
        super().__init__(**kwargs)
        self.reload_pushed = reload_pushed

    def create_rate_deck(self, name, *, description="", lrn_billing=True, **_):
        self.created.append({"name": name, "description": description, "lrn": lrn_billing})
        response = {"id": 199, "name": name}
        if self.reload_pushed is not _ABSENT:
            response["reload_pushed"] = self.reload_pushed
        return response


def test_a_missing_reload_warns_on_create(tmp_path, capsys):
    code = run(ReloadPortal(False), conversion(tmp_path))

    assert "did not push a reload" in capsys.readouterr().out
    assert code == 0          # not a failure: the deck exists


def test_the_result_marks_a_pending_reload(tmp_path):
    result = publish(ReloadPortal(False), deck_name="D", carrier_name="C", trunk_name="T",
                     conversion=conversion(tmp_path), ask=answer("r"))

    assert result.reload_pending is True
    assert result.exit_code == 0


def test_a_pushed_reload_is_silent(tmp_path, capsys):
    run(ReloadPortal(True), conversion(tmp_path))

    assert "did not push a reload" not in capsys.readouterr().out


def test_an_absent_reload_field_is_unknown_not_a_warning(tmp_path, capsys):
    """An older or newer API than we know must not be reported as a failure."""
    run(ReloadPortal(_ABSENT), conversion(tmp_path))

    assert "did not push a reload" not in capsys.readouterr().out


def test_a_reused_deck_reports_no_pending_reload(tmp_path):
    """Reuse creates nothing, so there is no creation response to read."""
    result = publish(FakePortal(existing=55), deck_name="D", carrier_name="C", trunk_name="T",
                     conversion=conversion(tmp_path), ask=answer("r"))

    assert result.reload_pending is False


def test_reload_not_pushed_only_matches_an_explicit_false():
    from publish import reload_not_pushed

    assert reload_not_pushed({"reload_pushed": False}) is True
    assert reload_not_pushed({"reload_pushed": True}) is False
    assert reload_not_pushed({}) is False
    assert reload_not_pushed({"reload_pushed": None}) is False

# --- the pipeline guarantees the invariant itself --------------------------

def _write(tmp_path, name, rows=1):
    """A minimal carrier-style CSV with ``rows`` distinct prefixes.

    Distinct on purpose: a repeated prefix is itself a validation error, which would stop the
    run before the step under test.
    """
    path = tmp_path / name
    body = "".join(f"12012{i:02d},0.001,0.001,12,6\n" for i in range(rows))
    path.write_text("Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur\n" + body,
                    encoding="utf-8")
    return path


def test_a_conversion_that_wrote_files_never_carries_an_error(tmp_path):
    """Enforced in pipeline, not left to every caller to remember."""
    from pipeline import convert_files

    deck = _write(tmp_path, "rates.csv", rows=2)
    result = convert_files([deck], billing_cycle="12/6", effective_date="11/1/2026",
                           out_dir=tmp_path / "out")

    if result.written_paths:
        assert not any(issue.level == "error" for issue in result.issues)


def test_the_second_validation_pass_can_stop_the_run(tmp_path, monkeypatch):
    """Stamping the date can invalidate a deck that passed a moment earlier."""
    import pipeline

    deck = _write(tmp_path, "rates.csv", rows=2)
    real_stamp = pipeline._stamp

    def stamp_with_a_bad_date(frames, _effective_date):
        frames = real_stamp(frames, "not-a-date")
        return frames

    monkeypatch.setattr(pipeline, "_stamp", stamp_with_a_bad_date)

    result = pipeline.convert_files([deck], billing_cycle="12/6",
                                    effective_date="11/1/2026", out_dir=tmp_path / "out")

    assert any(issue.code == "bad_effective_date" and issue.level == "error"
               for issue in result.issues)
    assert result.written_paths == [], "an invalid date must not produce a file"
