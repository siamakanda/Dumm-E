"""CLI tests for dumm_e: the portal is mocked, nothing touches the network."""
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import config
import dumm_e
import assignments
from domain import Conversion
from validator import Issue
from ui import console


def setup_function():
    """Assertions check wording, so pin plain ASCII with no colour codes."""
    console.configure(unicode=False, color=False)


def teardown_function():
    console.configure(unicode=None, color=None)


FIXTURES = pathlib.Path(__file__).parent / "fixtures"
ANI = FIXTURES / "ANI_10_28_2026_rates.csv"


class FakePortal:
    """Records every write; the context manager logs in but does nothing else."""

    carriers = [{"id": 1, "name": "BTCL"}]
    trunks = [
        {"id": 10, "carrier_id": 1, "name": "BTCL TNT TRUNK", "tech_prefix": "6060"},
        {"id": 11, "carrier_id": 1, "name": "USA CONVO (C)", "tech_prefix": ""},
    ]

    def __init__(self):
        self.created = []
        self.uploaded = []
        self.deleted = []
        self.assigned = []
        self.deck_ids = {t["id"]: None for t in self.trunks}
        self.existing = None
        self._next_id = 199

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def list_carriers(self):
        return list(self.carriers)

    def list_trunks(self, carrier_id=None):
        return list(self.trunks)

    def get_trunk(self, trunk_id):
        trunk = next(t for t in self.trunks if t["id"] == trunk_id)
        return {**trunk, "rate_deck_id": self.deck_ids.get(trunk_id)}

    def get_deck(self, deck_id):
        return {"id": deck_id, "enabled": True, "rate_count": 3}

    def assign_rate_deck(self, trunk_id, deck_id, *, inbound=False, trunk=None):
        self.assigned.append((trunk_id, deck_id))
        self.deck_ids[trunk_id] = deck_id
        return {"id": trunk_id, "rate_deck_id": deck_id}

    def find_deck_id(self, name):
        return self.existing

    def create_rate_deck(self, name, *, description="", lrn_billing=True, **_):
        self.created.append({"name": name, "lrn": lrn_billing, "description": description})
        response = {"id": self._next_id, "name": name, "reload_pushed": True}
        self._next_id += 1
        return response

    def upload_rate_deck(self, deck_id, csv_path):
        self.uploaded.append((deck_id, pathlib.Path(csv_path).name))
        return {"ok": True, "imported": 3, "errors": 0}

    def delete_rate_deck(self, deck_id):
        self.deleted.append(deck_id)
        return True


@pytest.fixture
def fake(monkeypatch):
    portal = FakePortal()
    monkeypatch.setattr(dumm_e, "Portal", lambda: portal)
    return portal


@pytest.fixture
def answer(monkeypatch):
    """Patch the interactive prompt with a canned answer (default '2')."""
    def _set(value="2"):
        monkeypatch.setattr(dumm_e, "_make_ask", lambda: lambda _q: value)
    return _set


def run(argv):
    return dumm_e.main(argv)


def base_args(tmp_path, *extra):
    return [str(ANI), "--trunk", "BTCL TNT TRUNK", "--billing-cycle", "12/6",
            "--effective-date", "11/14/2026", "--out-dir", str(tmp_path)] + list(extra)


# --- the run goes straight through to upload ---------------------------------

def test_run_creates_deck_and_uploads(fake, tmp_path, capsys):
    code = run(base_args(tmp_path))

    assert code == 0
    assert len(fake.created) == 1
    assert fake.created[0]["name"] == "BTCL TNT 11/14/2026"
    assert fake.created[0]["lrn"] is True            # "Use LRN for billing"
    assert len(fake.uploaded) == 1
    assert fake.uploaded[0][0] == 199
    out = capsys.readouterr().out
    assert "BTCL TNT 11/14/2026" in out
    assert "done" in out


def test_run_stores_api_response(fake, tmp_path):
    run(base_args(tmp_path))

    lines = config.DECK_RESPONSES.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert '"id": 199' in lines[0]
    assert '"reload_pushed": true' in lines[0]


def test_converted_files_land_in_inbox_converted(fake):
    """With no --out-dir, converted decks are written to inbox/converted/."""
    run([str(ANI), "--trunk", "BTCL TNT TRUNK", "--billing-cycle", "12/6",
         "--effective-date", "11/14/2026"])

    assert list(config.CONVERTED_DIR.glob("*.converted.csv"))


def test_upload_failure_is_reported(fake, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(FakePortal, "upload_rate_deck",
                        lambda self, deck_id, csv_path: {"ok": False, "error": "boom"})

    code = run(base_args(tmp_path))

    assert code == 1
    assert "FAILED: boom" in capsys.readouterr().out


def test_failed_upload_removes_the_new_empty_deck(fake, tmp_path, monkeypatch, capsys):
    """A deck created in this run must not be left empty on the switch."""
    monkeypatch.setattr(FakePortal, "upload_rate_deck",
                        lambda self, deck_id, csv_path: {"ok": False, "error": "boom"})

    run(base_args(tmp_path))

    assert fake.deleted == [199]
    assert "removed the empty deck 199" in capsys.readouterr().out


def test_failed_upload_keeps_an_existing_deck(fake, tmp_path, answer, monkeypatch, capsys):
    """If we reused a pre-existing deck we must not delete it on failure."""
    fake.existing = 42
    answer("r")
    monkeypatch.setattr(FakePortal, "upload_rate_deck",
                        lambda self, deck_id, csv_path: {"ok": False, "error": "boom"})

    run(base_args(tmp_path))

    assert fake.deleted == []
    assert "FAILED: boom" in capsys.readouterr().out


def test_portal_error_is_reported_not_raised(fake, tmp_path, monkeypatch, capsys):
    """A rejected login / failed API call must print a clean error, not a traceback."""
    monkeypatch.setattr(FakePortal, "create_rate_deck",
                        lambda self, *a, **k: (_ for _ in ()).throw(
                            RuntimeError("create deck failed (500): boom")))

    code = run(base_args(tmp_path))

    assert code == 2
    assert "create deck failed (500)" in capsys.readouterr().err


# --- existing deck: never a duplicate ---------------------------------------

def test_existing_deck_reuse_does_not_create_another(fake, tmp_path, answer):
    fake.existing = 42
    answer("r")

    code = run(base_args(tmp_path))

    assert code == 0
    assert fake.created == []                 # never a duplicate deck
    assert fake.uploaded[0][0] == 42


def test_existing_deck_abort_writes_nothing(fake, tmp_path, answer):
    fake.existing = 42
    answer("a")

    code = run(base_args(tmp_path))

    assert code == 0
    assert fake.created == [] and fake.uploaded == []


# --- blocking paths ---------------------------------------------------------

def test_validation_error_uploads_nothing(fake, tmp_path, capsys):
    bad = tmp_path / "bad.csv"
    bad.write_text("Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur\n1201200,abc,0.001,12,6\n",
                   encoding="utf-8")

    code = run([str(bad), "--trunk", "BTCL TNT TRUNK", "--billing-cycle", "12/6",
                "--effective-date", "11/14/2026", "--out-dir", str(tmp_path)])

    assert code == 1
    assert fake.created == [] and fake.uploaded == []
    assert "bad_rate" in capsys.readouterr().err


def test_unknown_trunk_errors(fake, tmp_path, capsys):
    code = run([str(ANI), "--trunk", "NOPE", "--billing-cycle", "12/6",
                "--effective-date", "11/14/2026", "--out-dir", str(tmp_path)])

    assert code == 2
    assert "not found" in capsys.readouterr().err.lower()


def test_noninteractive_missing_flag_errors(fake, tmp_path, monkeypatch, capsys):
    class _NotATty:
        def isatty(self):
            return False

    monkeypatch.setattr(sys, "stdin", _NotATty())

    code = run([str(ANI), "--trunk", "BTCL TNT TRUNK", "--out-dir", str(tmp_path)])

    assert code == 2
    assert "effective date" in capsys.readouterr().err.lower()


def test_prompt_eof_is_a_clean_error(fake, monkeypatch, tmp_path, capsys):
    """Redirected stdin (a pipe/file) must not raise an uncaught EOFError."""
    class _Tty:
        def isatty(self):
            return True

    monkeypatch.setattr(sys, "stdin", _Tty())
    monkeypatch.setattr("builtins.input", lambda _prompt="": (_ for _ in ()).throw(EOFError()))

    code = dumm_e.main([str(ANI), "--billing-cycle", "12/6", "--effective-date", "11/14/2026",
                        "--out-dir", str(tmp_path)])

    assert code == 2
    assert "no input available" in capsys.readouterr().err.lower()


# --- inbox scan -------------------------------------------------------------

def test_no_files_uses_the_drop_folder(fake, tmp_path, capsys):
    """With no arguments Dumm-E CLI scans inbox/ instead of asking for a path."""
    deck = config.INBOX_DIR / "dropped.csv"
    deck.write_text("Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur\n"
                    "1201200,0.001,0.001,12,6\n", encoding="utf-8")

    code = run(["--trunk", "BTCL TNT TRUNK", "--effective-date", "11/14/2026",
                "--out-dir", str(tmp_path)])

    assert code == 0
    out = capsys.readouterr().out
    assert "dropped.csv" in out
    assert len(fake.uploaded) == 1


def test_converted_folder_is_never_reingested(fake, tmp_path):
    deck = config.INBOX_DIR / "dropped.csv"
    deck.write_text("Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur\n"
                    "1201200,0.001,0.001,12,6\n", encoding="utf-8")
    already = config.CONVERTED_DIR / "old.converted.csv"
    already.write_text("prefix,destination\n", encoding="utf-8")

    code = run(["--trunk", "BTCL TNT TRUNK", "--effective-date", "11/14/2026",
                "--out-dir", str(tmp_path)])

    assert code == 0
    assert len(fake.uploaded) == 1            # the converted file is not treated as input


def test_empty_drop_folder_explains_what_to_do(fake, capsys):
    code = run(["--trunk", "BTCL TNT TRUNK"])

    assert code == 2
    err = capsys.readouterr().err
    assert "no rate deck files" in err
    assert "inbox" in err


# --- trunk menu & merge -----------------------------------------------------

def test_trunk_menu_selection(fake, tmp_path, answer, capsys):
    answer("2")

    code = run([str(ANI), "--billing-cycle", "12/6", "--effective-date", "11/14/2026",
                "--out-dir", str(tmp_path)])

    assert code == 0
    assert "USA CONVO (C)" in capsys.readouterr().out


def test_merge_two_files_single_upload(fake, tmp_path):
    first = tmp_path / "first.csv"
    first.write_text("Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur\n"
                     "1201200,0.001,0.001,12,6\n", encoding="utf-8")
    second = tmp_path / "second.csv"
    second.write_text("Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur\n"
                      "1201300,0.002,0.002,12,6\n", encoding="utf-8")

    code = run([str(first), str(second), "--trunk", "BTCL TNT TRUNK", "--billing-cycle", "12/6",
                "--effective-date", "11/14/2026", "--merge", "--out-dir", str(tmp_path)])

    assert code == 0
    assert len(fake.uploaded) == 1


# --- assignment step --------------------------------------------------------

def _jobs():
    conn = assignments.connect()
    try:
        return [dict(row) for row in conn.execute("SELECT * FROM assignments ORDER BY id")]
    finally:
        conn.close()


def test_no_assign_flag_stops_after_upload(fake, tmp_path):
    code = run(base_args(tmp_path, "--no-assign"))

    assert code == 0
    assert fake.assigned == []
    assert _jobs() == []


def test_assign_date_schedules_a_future_job(fake, tmp_path):
    code = run(base_args(tmp_path, "--assign-date", "12/01/2027"))

    assert code == 0
    assert fake.assigned == []
    row = _jobs()[0]
    assert row["run_at"] == "2027-12-01T00:00:00Z"
    assert (row["trunk_id"], row["deck_id"]) == (10, 199)


def test_run_scheduled_assigns_due_jobs(fake):
    assignments.schedule(deck_id=199, deck_name="D", trunk_id=10,
                         trunk_name="BTCL TNT TRUNK", run_at="2000-01-01T00:00:00Z")

    code = run(["--run-scheduled"])

    assert code == 0
    assert fake.assigned == [(10, 199)]


def test_list_assignments_prints_the_queue(fake, capsys):
    assignments.schedule(deck_id=199, deck_name="BTCL TNT 12/01/2026", trunk_id=10,
                         trunk_name="BTCL TNT TRUNK", run_at="2026-12-01T00:00:00Z")

    code = run(["--list-assignments"])

    out = capsys.readouterr().out
    assert code == 0
    assert "RUN AT (UTC)" in out
    assert "12/01/2026 00:00 UTC" in out
    assert "BTCL TNT 12/01/2026" in out
    assert "BTCL TNT TRUNK" in out


def test_list_assignments_empty(fake, capsys):
    assert run(["--list-assignments"]) == 0
    assert "no scheduled assignments" in capsys.readouterr().out


def test_assignment_status_is_a_labelled_badge():
    """Each status row carries a glyph alongside the word, not colour alone."""
    row = {"id": 3, "run_at": "2026-12-01T00:00:00Z", "status": assignments.PENDING,
           "deck_name": "BTCL TNT 12/01/2026", "deck_id": 199, "trunk_name": "BTCL TNT TRUNK"}

    cells = dumm_e._assignment_cells(row)

    assert cells[0] == "3"
    assert "pending" in cells[2]
    assert cells[2].strip() != "pending"          # a glyph precedes the word
    assert cells[3] == "BTCL TNT 12/01/2026 #199"


def test_cancel_assignment_flag(fake, capsys):
    job_id = assignments.schedule(deck_id=199, deck_name="D", trunk_id=10,
                                  trunk_name="BTCL TNT TRUNK",
                                  run_at="2026-12-01T00:00:00Z")

    code = run(["--cancel-assignment", str(job_id)])

    assert code == 0
    assert _jobs()[0]["status"] == assignments.CANCELLED
    assert "cancelled" in capsys.readouterr().out


def test_cancel_unknown_assignment_returns_one(fake, capsys):
    assert run(["--cancel-assignment", "999"]) == 1
    assert "not found" in capsys.readouterr().err


@pytest.mark.parametrize("flag,value", [
    ("--billing-cycle", "bad"),
    ("--effective-date", "whenever"),
    ("--assign-date", "whenever"),
])
def test_invalid_cli_flags_fail_before_touching_portal(monkeypatch, tmp_path, capsys, flag, value):
    def explode():
        raise AssertionError("Portal should not be constructed for invalid CLI flags")

    monkeypatch.setattr(dumm_e, "Portal", explode)

    code = run([str(ANI), "--trunk", "BTCL TNT TRUNK", "--out-dir", str(tmp_path), flag, value])

    assert code == 2
    assert capsys.readouterr().err.strip()


def test_list_assignments_prints_queue_without_portal(monkeypatch, capsys):
    monkeypatch.setattr(dumm_e, "Portal", lambda: (_ for _ in ()).throw(AssertionError("no network")))
    assignments.schedule(deck_id=199, deck_name="BTCL TNT 12/01/2026", trunk_id=10,
                         trunk_name="BTCL TNT TRUNK", run_at="2026-12-01T00:00:00Z")

    code = run(["--list-assignments"])

    assert code == 0
    out = capsys.readouterr().out
    assert "BTCL TNT 12/01/2026" in out
    assert "pending" in out


def test_keyboard_interrupt_prints_clean_message(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(dumm_e, "Portal", lambda: (_ for _ in ()).throw(KeyboardInterrupt()))

    code = run(base_args(tmp_path))

    assert code == 130
    assert "cancelled" in capsys.readouterr().err.lower()


def test_missing_credentials_returns_clean_error_code(monkeypatch, tmp_path, capsys):
    import config as cfg

    monkeypatch.setattr(cfg, "USERNAME", "")
    monkeypatch.setattr(cfg, "PASSWORD", "")

    code = run(base_args(tmp_path))

    assert code == 2
    assert "PORTAL_USERNAME" in capsys.readouterr().err


def test_assign_now_and_assign_date_conflict(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(dumm_e, "Portal",
                        lambda: (_ for _ in ()).throw(AssertionError("no portal")))

    code = run([str(ANI), "--trunk", "BTCL TNT TRUNK", "--out-dir", str(tmp_path),
                "--assign-now", "--assign-date", "12/01/2027"])

    assert code == 2
    assert "not both" in capsys.readouterr().err


def test_no_assign_cannot_be_combined_with_assign_flags(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(dumm_e, "Portal",
                        lambda: (_ for _ in ()).throw(AssertionError("no portal")))

    code = run([str(ANI), "--trunk", "BTCL TNT TRUNK", "--out-dir", str(tmp_path),
                "--no-assign", "--assign-date", "12/01/2027"])

    assert code == 2
    assert "cannot be combined" in capsys.readouterr().err


# --- control-panel menu -----------------------------------------------------

class MenuAsk:
    def __init__(self, choices, reply=""):
        self.choices = iter(choices)
        self.reply = reply

    def select(self, _question, _options, **_kwargs):
        return next(self.choices)

    def __call__(self, _question):
        return self.reply


def test_menu_exit_returns_zero():
    assert dumm_e._menu(MenuAsk(["Quit"])) == 0


def test_menu_installs_the_worker(monkeypatch):
    called = []
    monkeypatch.setattr(dumm_e.scheduler, "install", lambda: called.append(True))

    assert dumm_e._menu(MenuAsk(["Hourly Worker", "Install worker", "Quit"])) == 0
    assert called == [True]


def test_menu_removes_the_worker(monkeypatch):
    called = []
    monkeypatch.setattr(dumm_e.scheduler, "remove", lambda: called.append(True))

    assert dumm_e._menu(MenuAsk(["Hourly Worker", "Remove worker", "Quit"], reply="y")) == 0
    assert called == [True]


def test_worker_submenu_back_returns_to_the_panel(monkeypatch):
    """Back must not exit the CLI - it drops one level."""
    called = []
    monkeypatch.setattr(dumm_e.scheduler, "install", lambda: called.append(True))

    assert dumm_e._menu(MenuAsk(["Hourly Worker", "Back", "Quit"])) == 0
    assert called == []


def test_deck_history_lists_the_saved_responses(tmp_path, monkeypatch, capsys):
    log = tmp_path / "deck_responses.jsonl"
    log.write_text('{"id": 201, "name": "BTCL TNT 12/01/2026", "lrn_billing": true}\n'
                   '{"id": 202, "name": "ANI Q3"}\n', encoding="utf-8")
    monkeypatch.setattr(config, "DECK_RESPONSES", log)

    dumm_e._deck_history()

    out = capsys.readouterr().out
    assert "Deck history" in out
    assert "BTCL TNT 12/01/2026" in out
    assert "ANI Q3" in out


def test_deck_history_says_so_when_empty(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(config, "DECK_RESPONSES", tmp_path / "missing.jsonl")

    dumm_e._deck_history()

    assert "no decks created yet" in capsys.readouterr().out


def test_trunk_status_flags_a_deck_that_was_deleted(monkeypatch, capsys):
    """A trunk can keep pointing at an id the switch no longer has - say so."""
    class _Portal:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def list_trunks(self):
            return [
                {"id": 87, "name": "BTCL TNT TRUNK", "tech_prefix": "6060", "rate_deck_id": 237},
                {"id": 88, "name": "USA CONVO (C)", "tech_prefix": "", "rate_deck_id": None},
                {"id": 89, "name": "FRACTEL", "tech_prefix": "", "rate_deck_id": 240},
            ]

        def list_decks(self):
            return [{"deck_id": 240, "name": "BTCL TNT 12/10/2026", "status": "enabled"}]

    monkeypatch.setattr(dumm_e, "Portal", lambda: _Portal())

    dumm_e._trunk_status()

    out = capsys.readouterr().out
    assert "BTCL TNT TRUNK" in out
    assert "#237 deleted" in out
    assert "#240 live" in out
    assert "nothing assigned" in out
    assert "1 trunk(s) point at a deck that no longer exists" in out


def test_trunk_status_marks_a_disabled_deck(monkeypatch, capsys):
    class _Portal:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def list_trunks(self):
            return [{"id": 1, "name": "T", "tech_prefix": "", "rate_deck_id": 5}]

        def list_decks(self):
            return [{"deck_id": 5, "name": "D", "status": "disabled"}]

    monkeypatch.setattr(dumm_e, "Portal", lambda: _Portal())

    dumm_e._trunk_status()

    assert "#5 disabled" in capsys.readouterr().out


def test_trunk_status_says_when_there_are_no_trunks(monkeypatch, capsys):
    class _Portal:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def list_trunks(self):
            return []

        def list_decks(self):
            return []

    monkeypatch.setattr(dumm_e, "Portal", lambda: _Portal())

    dumm_e._trunk_status()

    assert "no trunks on the portal" in capsys.readouterr().out


def test_menu_notes_line_up_with_every_menu_row(monkeypatch):
    """Notes are keyed by action; a positional list silently shifted when a row was added."""
    state_now = {"files": 1, "pending": 2, "decks": 3, "worker_text": "W", "last_trunk": None}
    notes = dumm_e._menu_notes(state_now)
    aligned = [notes.get(action[0], "") for _, action in dumm_e.MENU]

    assert len(aligned) == len(dumm_e.MENU)
    by_label = dict(zip((label for label, _ in dumm_e.MENU), aligned))
    assert by_label["Convert & Upload Ratedeck"] == "inbox: 1 file(s)"
    assert by_label["Scheduled Assignments"] == "2 pending"
    assert by_label["Deck History"] == "3 created"
    assert by_label["Hourly Worker"] == "W"
    assert by_label["Trunk Status"] == ""
    assert by_label["Quit"] == ""


def test_menu_panel_renders_every_row_without_crashing(monkeypatch):
    """The real crash: 9 menu rows but only 8 notes raised IndexError mid-panel."""
    monkeypatch.setattr(dumm_e, "_gather_state", lambda: {
        "files": 1, "pending": 0, "decks": 14, "worker_text": "", "last_trunk": None})

    assert dumm_e._menu(MenuAsk(["Quit"])) == 0


def test_short_notes_list_does_not_crash_the_selector():
    """Belt and braces: a caller passing too few notes must degrade, not raise."""
    chosen = dumm_e.ask_choice(
        _NotesAsk(notes=["only one"]),
        "Options",
        ["a", "b", "c"],
        notes=["only one"],
    )

    assert chosen == "a"


class _NotesAsk:
    """An ask whose select() forwards to the real renderer with a short notes list."""

    def __init__(self, notes):
        self.notes = notes

    def __call__(self, _question):
        return ""

    def select(self, question, options, **_kwargs):
        from prompting import _select_with_keys
        return _select_with_keys(question, options, read_key=lambda: "ENTER",
                                 notes=self.notes)


def test_deck_records_skips_a_corrupt_line(tmp_path, monkeypatch):
    """A half-written line must not take the whole history down."""
    log = tmp_path / "deck_responses.jsonl"
    log.write_text('{"id": 1}\nnot json\n{"id": 2}\n', encoding="utf-8")
    monkeypatch.setattr(config, "DECK_RESPONSES", log)

    assert [record["id"] for record in dumm_e._deck_records()] == [1, 2]


def test_convert_submenu_offers_choose_files():
    labels = [label for label, _ in dumm_e.CONVERT_MENU]

    assert labels[0] == "Convert inbox files"
    assert "Choose files to process..." in labels
    assert labels[-1] == "Back"


def test_menu_lists_and_cancels_a_job(capsys):
    job_id = assignments.schedule(deck_id=199, deck_name="D", trunk_id=10,
                                  trunk_name="BTCL TNT TRUNK",
                                  run_at="2026-12-01T00:00:00Z")
    row = assignments.get(job_id)
    ask = MenuAsk(["Scheduled Assignments", "View / cancel pending",
                   dumm_e._assignment_option(row), "Quit"], reply="y")

    assert dumm_e._menu(ask) == 0
    assert assignments.get(job_id)["status"] == assignments.CANCELLED
    assert "Scheduled assignments" in capsys.readouterr().out


def test_menu_flag_forces_the_panel(monkeypatch):
    ask = MenuAsk(["Quit"])
    monkeypatch.setattr(dumm_e, "_make_ask", lambda: ask)

    assert dumm_e.main(["--menu"]) == 0


def test_menu_without_a_terminal_exits_cleanly(capsys):
    assert dumm_e.main(["--menu"]) == 2
    assert "not interactive" in capsys.readouterr().err.lower()


# --- new control-panel actions ----------------------------------------------

def test_run_due_now_asks_before_touching_the_switch(monkeypatch):
    assignments.schedule(deck_id=199, deck_name="D", trunk_id=10,
                         trunk_name="T", run_at="2000-01-01T00:00:00Z")
    monkeypatch.setattr(dumm_e, "Portal",
                        lambda: (_ for _ in ()).throw(AssertionError("no portal")))

    assert dumm_e._run_due_now(lambda _q: "n") == 0


def test_choose_files_dispatches_the_named_file(monkeypatch, tmp_path):
    deck = tmp_path / "rates.csv"
    deck.write_text("x", encoding="utf-8")
    seen = {}
    monkeypatch.setattr(dumm_e, "_dispatch",
                        lambda args, _ask: seen.update(files=args.files) or 0)

    assert dumm_e._choose_files(lambda _q: str(deck)) == 0
    assert seen["files"] == [str(deck)]


def test_setup_login_saves_and_tests_the_credentials(monkeypatch):
    saved = {}
    monkeypatch.setattr(config, "save_credentials",
                        lambda user, password: saved.update(user=user, password=password))

    class _Portal:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def login(self):
            saved["login"] = True

    monkeypatch.setattr(dumm_e, "Portal", lambda: _Portal())
    replies = iter(["alice", "secret"])

    assert dumm_e._setup_login(lambda _q: next(replies)) == 0
    assert saved == {"user": "alice", "password": "secret", "login": True}


def test_setup_login_reprompts_instead_of_aborting(monkeypatch, capsys):
    """A blank answer is a typo, not a reason to throw the human out of the menu."""
    saved = {}
    secrets = ["", "secret"]
    monkeypatch.setattr(config, "save_credentials",
                        lambda user, password: saved.update(user=user, password=password))
    monkeypatch.setattr(dumm_e, "ask_secret", lambda _ask, _q: secrets.pop(0))

    class _Portal:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def login(self):
            pass

    monkeypatch.setattr(dumm_e, "Portal", lambda: _Portal())
    monkeypatch.setattr(config, "USERNAME", "")      # no pre-filled default to fall back to
    replies = iter(["", "alice"])

    assert dumm_e._setup_login(lambda _q: next(replies)) == 0
    assert saved == {"user": "alice", "password": "secret"}
    assert "can't be blank" in capsys.readouterr().out


def test_assignment_errors_are_shown_as_one_readable_line(fake, capsys):
    """The raw problem-details JSON belongs in assignments.jsonl, not on screen."""
    conn = assignments.connect()
    try:
        job_id = assignments.schedule(deck_id=199, deck_name="D", trunk_id=10,
                                      trunk_name="BTCL TNT TRUNK",
                                      run_at="2026-12-01T00:00:00Z", conn=conn)
        assignments.finish(job_id, assignments.FAILED, conn=conn, error=(
            'get deck 199 failed (404): {"type":"about:blank","title":"not found","status":404,'
            '"detail":"Rate deck not found.","instance":"/admin/v1/rate-decks/199",'
            '"request_id":"abc123"}\n'))
    finally:
        conn.close()

    dumm_e._list_assignments()

    out = capsys.readouterr().out
    assert "Rate deck not found." in out
    assert "request_id" not in out
    assert '"type"' not in out


def test_cancelled_rows_do_not_shout_about_their_old_error(capsys):
    """Cancelling is deliberate - reprinting the error that made you cancel it is noise."""
    conn = assignments.connect()
    try:
        job_id = assignments.schedule(deck_id=199, deck_name="D", trunk_id=10,
                                      trunk_name="T", run_at="2026-12-01T00:00:00Z", conn=conn)
        # A retrying job keeps the error from its last failed attempt, then gets cancelled.
        assignments.finish(job_id, assignments.PENDING, conn=conn,
                           error="get deck 199 failed (404): nope",
                           next_attempt_at="2026-12-02T00:00:00Z")
        assignments.cancel(job_id, conn=conn)
    finally:
        conn.close()

    dumm_e._list_assignments()

    out = capsys.readouterr().out
    assert "cancelled" in out
    assert "nope" not in out


def test_cancel_stays_in_the_queue_for_the_next_job(monkeypatch):
    """Cancelling 3 jobs used to take 3 trips through the main panel."""
    first = assignments.schedule(deck_id=1, deck_name="A", trunk_id=10, trunk_name="T",
                                 run_at="2026-12-01T00:00:00Z")
    second = assignments.schedule(deck_id=2, deck_name="B", trunk_id=10, trunk_name="T",
                                  run_at="2026-12-02T00:00:00Z")
    asks = [dumm_e._assignment_option(assignments.get(first)),
            dumm_e._assignment_option(assignments.get(second)),
            "Back"]

    assert dumm_e._manage_assignments(MenuAsk(asks, reply="y")) == 0
    assert assignments.get(first)["status"] == assignments.CANCELLED
    assert assignments.get(second)["status"] == assignments.CANCELLED


def test_save_credentials_merges_the_env_file(monkeypatch, tmp_path):
    env = tmp_path / ".env"
    env.write_text("OTHER=1\n", encoding="utf-8")
    monkeypatch.setattr(config, "ENV_FILE", env)

    config.save_credentials("alice", "secret")

    text = env.read_text(encoding="utf-8")
    assert "OTHER=1" in text
    assert "PORTAL_USERNAME=alice" in text
    assert "PORTAL_PASSWORD=secret" in text
    assert (config.USERNAME, config.PASSWORD) == ("alice", "secret")


def test_install_scheduler_flag(monkeypatch):
    called = []
    monkeypatch.setattr(dumm_e.scheduler, "install", lambda: called.append(True))

    assert dumm_e.main(["--install-scheduler"]) == 0
    assert called == [True]


def test_remove_scheduler_flag(monkeypatch):
    called = []
    monkeypatch.setattr(dumm_e.scheduler, "remove", lambda: called.append(True))

    assert dumm_e.main(["--remove-scheduler"]) == 0
    assert called == [True]


def test_wants_menu_only_with_no_args_on_a_tty(monkeypatch):
    class _Tty:
        def isatty(self):
            return True

    class _NotTty:
        def isatty(self):
            return False

    monkeypatch.setattr(dumm_e.sys, "stdin", _Tty())
    assert dumm_e._wants_menu([]) is True
    assert dumm_e._wants_menu(["--list-assignments"]) is False

    monkeypatch.setattr(dumm_e.sys, "stdin", _NotTty())
    assert dumm_e._wants_menu([]) is False


# --- warning confirmation & inbox archiving ---------------------------------

def _warning_conversion():
    return Conversion(issues=[Issue("warn", "prefix_shape", "odd prefix")])


def test_warning_confirmation_aborts_when_declined():
    assert dumm_e._confirm_warnings(_warning_conversion(), lambda _q: "n") is False


def test_warning_confirmation_proceeds_when_accepted():
    assert dumm_e._confirm_warnings(_warning_conversion(), lambda _q: "y") is True


def test_no_warnings_does_not_prompt():
    def explode(_question):
        raise AssertionError("should not ask without warnings")

    assert dumm_e._confirm_warnings(Conversion(), explode) is True


def test_warning_confirmation_proceeds_when_non_interactive():
    assert dumm_e._confirm_warnings(_warning_conversion(), None) is True


def test_uploaded_inbox_file_is_archived():
    source = config.INBOX_DIR / "rates.csv"
    source.write_text("x", encoding="utf-8")

    dumm_e._archive_sources([source])

    assert not source.exists()
    assert (config.PROCESSED_DIR / "rates.csv").exists()


def test_explicit_file_outside_the_inbox_is_not_moved(tmp_path):
    outside = tmp_path / "elsewhere.csv"
    outside.write_text("x", encoding="utf-8")

    dumm_e._archive_sources([outside])

    assert outside.exists()


def test_archiving_does_not_overwrite_an_existing_copy():
    source = config.INBOX_DIR / "rates.csv"
    source.write_text("new", encoding="utf-8")
    existing = config.PROCESSED_DIR / "rates.csv"
    existing.write_text("old", encoding="utf-8")

    dumm_e._archive_sources([source])

    assert existing.read_text(encoding="utf-8") == "old"
    assert len(list(config.PROCESSED_DIR.glob("rates_*.csv"))) == 1


def test_successful_upload_archives_the_inbox_original(fake, tmp_path):
    deck = config.INBOX_DIR / "dropped.csv"
    deck.write_text("Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur\n"
                    "1201200,0.001,0.001,12,6\n", encoding="utf-8")

    code = run(["--trunk", "BTCL TNT TRUNK", "--effective-date", "11/14/2026",
                "--out-dir", str(tmp_path)])

    assert code == 0
    assert not deck.exists()
    assert (config.PROCESSED_DIR / "dropped.csv").exists()
