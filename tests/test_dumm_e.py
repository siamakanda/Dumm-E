"""CLI tests for dumm_e: the portal is mocked, nothing touches the network."""
import json
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import config
import dumm_e
import assignments
import state
from domain import Cancelled, Conversion
from validator import Issue
from ui import console


def setup_function():
    """Assertions check wording, so pin plain ASCII with no colour codes."""
    console.configure(unicode=False, color=False)


def teardown_function():
    console.configure(unicode=None, color=None)


FIXTURES = pathlib.Path(__file__).parent / "fixtures"
ANI = FIXTURES / "ANI_10_28_2026_rates.csv"
BLC = FIXTURES / "BLC_Platinum_Plus_Q3_2026_11_02.csv"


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
        self.rate_count = 3
        self.rates = {}                    # deck_id -> active-deck rate rows
        self._next_id = 199
        # Set to a number to simulate a switch that silently imports fewer rates than sent.
        self.short_import = None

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
        return {"id": deck_id, "enabled": True, "rate_count": self.rate_count}

    def get_trunk_active_deck_id(self, trunk_id):
        return self.deck_ids.get(trunk_id)

    def get_deck_rows(self, deck_id):
        return list(self.rates.get(deck_id, []))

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
        if self.short_import is not None:
            return {"ok": True, "imported": self.short_import, "errors": 0}
        # Echo the real row count so the publish-path count check sees a faithful import.
        with open(csv_path, encoding="utf-8") as handle:
            imported = max(0, sum(1 for _ in handle) - 1)
        return {"ok": True, "imported": imported, "errors": 0}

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
    fake.rate_count = 0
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

    run(base_args(tmp_path, "--effective-date", "12/31/2026"))

    assert fake.deleted == []
    assert "FAILED: boom" in capsys.readouterr().out


def test_a_corrupt_inbox_file_is_reported_not_raised(fake, monkeypatch, capsys):
    """A bad zip is a user error with a clear message, not a traceback."""
    bad = config.INBOX_DIR / "bad.zip"
    bad.write_bytes(b"this is not a zip file")
    monkeypatch.setattr(dumm_e, "_needs_setup", lambda _args: False)

    code = run(["--trunk", "BTCL TNT TRUNK", "--effective-date", "11/14/2026"])

    assert code == 2
    err = capsys.readouterr().err
    assert "not a valid zip file" in err
    assert "Traceback" not in err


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

    code = run(base_args(tmp_path, "--effective-date", "12/31/2026"))

    assert code == 0
    assert fake.created == []                 # never a duplicate deck
    assert fake.uploaded[0][0] == 42


def test_existing_deck_abort_writes_nothing(fake, tmp_path, answer):
    fake.existing = 42
    answer("a")

    code = run(base_args(tmp_path, "--effective-date", "12/31/2026"))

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

    code = run([str(ANI), "--billing-cycle", "12/6", "--effective-date", "12/31/2026",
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
    assert "No Scheduled Assignments" in capsys.readouterr().out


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


def test_cancelled_is_reported_cleanly(monkeypatch, capsys):
    """ESC at a prompt is a normal abort in a direct CLI run, not a traceback."""
    monkeypatch.setattr(dumm_e, "_needs_setup", lambda _args: False)
    monkeypatch.setattr(dumm_e, "_dispatch",
                        lambda _args, _ask: (_ for _ in ()).throw(Cancelled()))

    code = run(["deck.csv"])

    assert code == 130
    assert "cancelled" in capsys.readouterr().err.lower()


def test_missing_credentials_explains_setup_up_front(monkeypatch, tmp_path, capsys):
    """A fresh clone must say what is missing at launch, not several prompts deep."""
    import config as cfg

    monkeypatch.setattr(cfg, "USERNAME", "")
    monkeypatch.setattr(cfg, "PASSWORD", "")
    monkeypatch.setattr(dumm_e, "_make_ask", lambda: MenuAsk([], reply="n"))

    code = run(base_args(tmp_path))

    assert code == 2
    out = capsys.readouterr().out
    assert "First Run Setup" in out
    assert "portal login" in out.lower()


def test_setup_says_to_edit_env_and_stops(monkeypatch, tmp_path, capsys):
    """There is no in-app login: the run explains the file and exits, rather than prompting."""
    import config as cfg

    monkeypatch.setattr(cfg, "USERNAME", "")
    monkeypatch.setattr(cfg, "PASSWORD", "")

    code = run(base_args(tmp_path))

    assert code == 2
    out = capsys.readouterr().out
    assert "edit" in out.lower()
    assert ".env" in out


def test_assign_now_and_assign_date_conflict(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(dumm_e, "Portal",
                        lambda: (_ for _ in ()).throw(AssertionError("no portal")))

    code = run([str(ANI), "--trunk", "BTCL TNT TRUNK", "--out-dir", str(tmp_path),
                "--assign-now", "--assign-date", "12/01/2027"])

    assert code == 2
    assert "not both" in capsys.readouterr().err


def test_dry_run_never_touches_the_portal(monkeypatch, capsys):
    deck = config.INBOX_DIR / "rates.csv"
    deck.write_text("Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur\n"
                    "1201200,0.001,0.001,12,6\n", encoding="utf-8")
    monkeypatch.setattr(dumm_e, "Portal",
                        lambda: (_ for _ in ()).throw(AssertionError("no portal in dry run")))

    code = run(["--dry-run", "--trunk", "BTCL TNT TRUNK",
                "--effective-date", "12/31/2026"])

    assert code == 0
    out = capsys.readouterr().out
    assert "Run Summary" in out
    assert "dry run" in out.lower()
    assert deck.exists()                      # nothing archived
    assert list(config.CONVERTED_DIR.glob("*.converted.csv"))


def test_dry_run_rejects_assignment_flags(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(dumm_e, "Portal",
                        lambda: (_ for _ in ()).throw(AssertionError("no portal")))

    code = run([str(ANI), "--dry-run", "--assign-now", "--out-dir", str(tmp_path)])

    assert code == 2
    assert "dry-run" in capsys.readouterr().err


def test_assign_now_cannot_take_a_time(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(dumm_e, "Portal",
                        lambda: (_ for _ in ()).throw(AssertionError("no portal")))

    code = run([str(ANI), "--trunk", "BTCL TNT TRUNK", "--out-dir", str(tmp_path),
                "--assign-now", "--assign-time", "22:00"])

    assert code == 2
    assert "assign-time" in capsys.readouterr().err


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
    monkeypatch.setattr(dumm_e.scheduler, "install", lambda minutes: called.append(minutes))

    assert dumm_e._menu(MenuAsk(["Worker Settings", "Install Worker", "Quit"])) == 0
    assert called and called[0] == dumm_e.scheduler.configured_interval()


def test_menu_removes_the_worker(monkeypatch):
    called = []
    monkeypatch.setattr(dumm_e.scheduler, "remove", lambda: called.append(True))

    assert dumm_e._menu(MenuAsk(["Worker Settings", "Remove Worker", "Quit"], reply="y")) == 0
    assert called == [True]


def test_menu_sets_the_worker_interval(monkeypatch):
    """Picking a slot saves it, and reinstalls when a worker is already present."""
    saved, reinstalled = [], []
    monkeypatch.setattr(dumm_e.scheduler, "save_interval", lambda m: saved.append(m))
    monkeypatch.setattr(dumm_e.scheduler, "installed", lambda: True)
    monkeypatch.setattr(dumm_e.scheduler, "install", lambda minutes: reinstalled.append(minutes))

    labels = [dumm_e.worker_schedule.menu_label(m) for m in dumm_e.config.WORKER_INTERVAL_SLOTS]
    target = labels[dumm_e.config.WORKER_INTERVAL_SLOTS.index(15)]
    menu = MenuAsk(["Worker Settings", "Set Run Interval", target, "Quit"])

    assert dumm_e._menu(menu) == 0
    assert saved == [15]
    assert reinstalled == [15]


def test_menu_tests_the_worker(monkeypatch):
    called = []
    monkeypatch.setattr(dumm_e, "_test_worker", lambda: called.append(True) or 0)

    assert dumm_e._menu(MenuAsk(["Worker Settings", "Test Worker", "Quit"])) == 0
    assert called == [True]


def test_worker_submenu_back_returns_to_the_panel(monkeypatch):
    """Back must not exit the CLI - it drops one level."""
    called = []
    monkeypatch.setattr(dumm_e.scheduler, "install", lambda minutes: called.append(True))

    assert dumm_e._menu(MenuAsk(["Worker Settings", "Back", "Quit"])) == 0
    assert called == []


def test_deck_history_lists_the_saved_responses(tmp_path, monkeypatch, capsys):
    log = tmp_path / "deck_responses.jsonl"
    log.write_text('{"id": 201, "name": "BTCL TNT 12/01/2026", "lrn_billing": true, '
                   '"created_at": "2026-12-09T12:00:00Z"}\n'
                   '{"id": 202, "name": "ANI Q3"}\n', encoding="utf-8")
    monkeypatch.setattr(config, "DECK_RESPONSES", log)

    dumm_e._deck_history()

    out = capsys.readouterr().out
    assert "Deck History" in out
    assert "BTCL TNT 12/01/2026" in out
    assert "ANI Q3" in out
    assert "LRN" in out and "CREATED" in out


def test_deck_history_says_so_when_empty(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(config, "DECK_RESPONSES", tmp_path / "missing.jsonl")

    dumm_e._deck_history()

    assert "No Decks Created Yet" in capsys.readouterr().out


def test_deck_history_shows_every_deck_not_just_the_last_ten(tmp_path, monkeypatch, capsys):
    log = tmp_path / "deck_responses.jsonl"
    log.write_text("".join(f'{{"id": {i}, "name": "deck-{i:02d}"}}\n'
                           for i in range(1, 16)), encoding="utf-8")
    monkeypatch.setattr(config, "DECK_RESPONSES", log)

    dumm_e._deck_history()
    out = capsys.readouterr().out

    assert "deck-01" in out and "deck-05" in out and "deck-15" in out
    assert "15 deck(s)" in out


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

    assert "No trunks on the portal" in capsys.readouterr().out


def test_menu_notes_line_up_with_every_menu_row(monkeypatch):
    """Notes are keyed by action; a positional list silently shifted when a row was added."""
    state_now = {"files": 1, "pending": 2, "decks": 3, "worker_text": "W", "last_trunk": None}
    notes = dumm_e._menu_notes(state_now)
    aligned = [notes.get(action[0], "") for _, action in dumm_e.MENU]

    assert len(aligned) == len(dumm_e.MENU)
    by_label = dict(zip((label for label, _ in dumm_e.MENU), aligned))
    assert by_label["Convert & Upload Ratedeck"] == "Inbox: 1 file(s)"
    assert by_label["Scheduled Assignments"] == "2 Pending"
    assert by_label["Worker Settings"] == "W"
    # What's Live replaced Trunk Status + Deck History; it carries no counter of its own.
    assert by_label["What's Live"] == ""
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


def test_convert_submenu_offers_all_and_some():
    """Taking the whole inbox stays the fast path; picking a subset sits right below it."""
    labels = [label for label, _ in dumm_e.CONVERT_MENU]

    assert labels[0] == "Convert all inbox files"
    assert "Choose which inbox files..." in labels
    assert "Choose files from another folder..." in labels
    assert labels[-1] == "Back"


def test_menu_lists_and_cancels_a_job(capsys):
    job_id = assignments.schedule(deck_id=199, deck_name="D", trunk_id=10,
                                  trunk_name="BTCL TNT TRUNK",
                                  run_at="2026-12-01T00:00:00Z")
    row = assignments.get(job_id)
    ask = MenuAsk(["Scheduled Assignments", "View / cancel pending",
                   dumm_e._assignment_option(row), "Cancel it", "Back"], reply="y")

    assert dumm_e._menu(ask) == 0
    assert assignments.get(job_id)["status"] == assignments.CANCELLED
    assert "Scheduled Assignments" in capsys.readouterr().out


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
    monkeypatch.setattr(dumm_e, "_native_pick", lambda: (False, None))
    monkeypatch.setattr(dumm_e, "_dispatch",
                        lambda args, _ask: seen.update(files=args.files) or 0)

    assert dumm_e._choose_files(lambda _q: str(deck)) == 0
    assert seen["files"] == [str(deck)]


def test_choose_files_uses_a_native_picker_when_available(monkeypatch, tmp_path):
    deck = tmp_path / "rates.csv"
    deck.write_text("x", encoding="utf-8")
    seen = {}
    monkeypatch.setattr(dumm_e, "_native_pick", lambda: (True, deck))
    monkeypatch.setattr(dumm_e, "_dispatch",
                        lambda args, _ask: seen.update(files=args.files) or 0)

    def no_ask(_question):
        raise AssertionError("must not ask to type a path when a picker is available")

    assert dumm_e._choose_files(no_ask) == 0
    assert seen["files"] == [str(deck)]


def test_choose_files_cancel_in_the_native_picker_does_nothing(monkeypatch):
    monkeypatch.setattr(dumm_e, "_native_pick", lambda: (True, None))

    def no_ask(_question):
        raise AssertionError("cancel must not fall back to typing a path")

    assert dumm_e._choose_files(no_ask) == 0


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
    asks = [dumm_e._assignment_option(assignments.get(first)), "Cancel it",
            dumm_e._assignment_option(assignments.get(second)), "Cancel it",
            "Back"]

    assert dumm_e._manage_assignments(MenuAsk(asks, reply="y")) == 0
    assert assignments.get(first)["status"] == assignments.CANCELLED
    assert assignments.get(second)["status"] == assignments.CANCELLED


def test_credentials_are_not_written_by_the_app(tmp_path):
    """There is no in-app login: .env is hand-edited, so nothing may overwrite it."""
    env = tmp_path / ".env"
    env.write_text("OTHER=1\n", encoding="utf-8")

    assert not hasattr(config, "save_credentials"), "the app must not rewrite .env"


def test_install_scheduler_flag(monkeypatch):
    called = []
    monkeypatch.setattr(dumm_e.scheduler, "install", lambda minutes: called.append(minutes))

    assert dumm_e.main(["--install-scheduler"]) == 0
    assert called and called[0] == dumm_e.scheduler.configured_interval()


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


def test_archive_failure_is_a_warning_not_a_crash(monkeypatch, capsys):
    source = config.INBOX_DIR / "rates.csv"
    source.write_text("x", encoding="utf-8")
    monkeypatch.setattr(dumm_e.shutil, "move",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("locked")))

    dumm_e._archive_sources([source])

    assert source.exists()
    assert "could not archive" in capsys.readouterr().out

# --- status panel -----------------------------------------------------------

def _status_state(**overrides):
    base = {
        "files": 0, "pending": 0, "failed": 0,
        "worker_text": "", "worker_level": "ok", "worker_message": "ran 2h ago",
        "worker": {"installed": True, "enabled": True, "next_run": None,
                   "interactive_only": False},
        "last_trunk": "BTCL TNT TRUNK", "decks": 14,
    }
    base.update(overrides)
    return base


def test_status_panel_is_a_closed_box(capsys):
    dumm_e._paint_status(_status_state())

    rows = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert len({len(line) for line in rows}) == 1


def test_status_panel_shows_zero_counters_plainly(capsys):
    """A zero is a real answer, so it prints (0) rather than disappearing."""
    dumm_e._paint_status(_status_state(files=0, pending=0))

    out = capsys.readouterr().out
    assert "empty" in out
    assert "(0)" in out


def test_status_panel_shows_live_counts(capsys):
    dumm_e._paint_status(_status_state(files=2, pending=3))

    out = capsys.readouterr().out
    assert "2 file(s)" in out
    assert "3 assignment(s)" in out


def test_status_panel_badges_a_healthy_worker_ok(capsys):
    dumm_e._paint_status(_status_state(worker_level="ok", worker_message="ran 2h ago"))

    out = capsys.readouterr().out
    assert "ran 2h ago" in out
    assert "[OK]" in out


def test_status_panel_badges_a_dead_worker_as_a_problem(capsys):
    """A worker that is not installed must never read as healthy."""
    dumm_e._paint_status(_status_state(
        worker_level="warn", worker_message="not installed - due assignments will not run"))

    out = capsys.readouterr().out
    assert "[WARN]" in out
    assert "not installed" in out


def test_status_panel_shows_the_next_run_when_known(capsys):
    dumm_e._paint_status(_status_state(
        worker={"installed": True, "enabled": True, "next_run": "2026-12-08T21:00:00",
                "interactive_only": True}))

    out = capsys.readouterr().out
    assert "Next Run" in out
    assert "12/08/2026 21:00" in out


def test_status_panel_hides_the_next_run_when_unknown(capsys):
    dumm_e._paint_status(_status_state())

    assert "Next Run" not in capsys.readouterr().out


def test_status_panel_explains_an_interactive_only_worker(capsys):
    dumm_e._paint_status(_status_state(
        worker={"installed": True, "enabled": True, "next_run": None,
                "interactive_only": True}))

    assert "only runs while you are logged in" in capsys.readouterr().out


def test_status_panel_says_when_no_trunk_was_ever_chosen(capsys):
    dumm_e._paint_status(_status_state(last_trunk=None))

    assert "not chosen yet" in capsys.readouterr().out


# --- cross-platform worker ------------------------------------------------

def test_status_panel_reports_a_linux_worker_without_mentioning_windows(capsys, monkeypatch):
    """On a server the panel must describe systemd, not Task Scheduler."""
    monkeypatch.setattr(dumm_e.scheduler.os, "name", "posix")
    monkeypatch.setattr(dumm_e.scheduler.systemd_timer, "available", lambda: True)
    monkeypatch.setattr(dumm_e.scheduler, "task_status", lambda: None)

    _level, message = dumm_e.scheduler.worker_health(None)

    assert "Windows" not in message
    assert "cron" in message or "scheduler" in message


def test_open_folder_prints_the_path_when_there_is_no_file_manager(monkeypatch, capsys):
    """A headless server has no xdg-open; printing the path is the useful answer."""
    monkeypatch.setattr(dumm_e.os, "name", "posix")
    monkeypatch.setattr(dumm_e.shutil, "which", lambda _name: None)

    dumm_e._open_folder(config.INBOX_DIR)

    assert "Folder" in capsys.readouterr().out


def test_archive_message_uses_the_host_separator(monkeypatch, capsys):
    """A Linux run must not print a Windows backslash."""
    monkeypatch.setattr(dumm_e.os, "sep", "/")
    source = config.INBOX_DIR / "sep_check.csv"
    source.write_text("x", encoding="utf-8")

    dumm_e._archive_sources([source])

    out = capsys.readouterr().out
    assert f"{config.PROCESSED_DIR.name}/" in out
    assert "\\" not in out

# --- failure surfacing and retry ------------------------------------------

def test_a_failed_assignment_shows_in_the_status_panel(capsys):
    """A failure the human cannot see is a failure they will not fix."""
    dumm_e._paint_status(_status_state(failed=2, files=0, pending=0))

    out = capsys.readouterr().out
    assert "Failed" in out
    assert "2 assignment(s) need attention" in out


def test_a_healthy_panel_shows_no_failed_row(capsys):
    dumm_e._paint_status(_status_state(failed=0))

    assert "Failed" not in capsys.readouterr().out


def test_the_assignments_note_leads_with_failures():
    note = dumm_e._assignment_note({"failed": 2, "pending": 3})

    assert note.startswith("2 Failed")
    assert "3 Pending" in note


def test_the_assignments_note_is_blank_when_nothing_is_queued():
    assert dumm_e._assignment_note({"failed": 0, "pending": 0}) == ""


def _failed_job():
    job_id = assignments.schedule(deck_id=199, deck_name="D", trunk_id=10, trunk_name="T",
                                  run_at="2026-12-01T00:00:00Z")
    conn = assignments.connect()
    try:
        assignments.claim(job_id, "2026-12-01T00:00:00Z", conn=conn)
        assignments.finish(job_id, assignments.FAILED, conn=conn, error="boom")
    finally:
        conn.close()
    return job_id


def test_a_failed_job_is_listed_as_actionable():
    """Failed jobs used to be invisible in the queue, so they could never be retried."""
    job_id = _failed_job()

    rows = [row for row in assignments.list_all() if dumm_e._is_actionable(row)]

    assert [row["id"] for row in rows] == [job_id]


def test_a_failed_job_offers_retry_and_cancel():
    labels = [label for label, _ in dumm_e._actions_for(assignments.get(_failed_job()))]

    assert labels == ["Retry it", "Cancel it"]


def test_retry_puts_a_failed_job_back_in_the_queue():
    job_id = _failed_job()

    dumm_e._retry_assignment(assignments.get(job_id))

    row = assignments.get(job_id)
    assert row["status"] == assignments.PENDING
    assert row["attempts"] == 0
    assert row["last_error"] is None


def test_a_pending_job_offers_reschedule_and_cancel():
    """A queued job can be moved or dropped - changing its time must not need a re-upload."""
    job_id = assignments.schedule(deck_id=1, deck_name="D", trunk_id=1, trunk_name="T",
                                  run_at="2026-12-01T00:00:00Z")

    labels = [label for label, _ in dumm_e._actions_for(assignments.get(job_id))]

    assert labels == ["Change date/time", "Cancel it"]


def test_a_running_job_offers_no_action():
    """It may already be PATCHing the trunk; cancelling would not undo that."""
    job_id = assignments.schedule(deck_id=1, deck_name="D", trunk_id=1, trunk_name="T",
                                  run_at="2026-12-01T00:00:00Z")
    conn = assignments.connect()
    try:
        assignments.claim(job_id, "2026-12-01T00:00:00Z", conn=conn)
    finally:
        conn.close()

    assert dumm_e._actions_for(assignments.get(job_id)) == []


def test_a_done_job_with_a_captured_prior_offers_rollback():
    job_id = assignments.schedule(deck_id=199, deck_name="D", trunk_id=87, trunk_name="T",
                                  run_at="2026-12-01T00:00:00Z")
    conn = assignments.connect()
    try:
        assignments.set_previous_deck(job_id, 150, conn=conn)
        assignments.claim(job_id, "2026-12-01T00:00:00Z", conn=conn)
        assignments.finish(job_id, assignments.DONE, conn=conn)
    finally:
        conn.close()

    labels = [label for label, _ in dumm_e._actions_for(assignments.get(job_id))]

    assert labels == ["Roll back to deck #150"]


def test_a_done_job_that_was_already_rolled_back_offers_nothing():
    job_id = assignments.schedule(deck_id=199, deck_name="D", trunk_id=87, trunk_name="T",
                                  run_at="2026-12-01T00:00:00Z")
    conn = assignments.connect()
    try:
        assignments.set_previous_deck(job_id, 150, conn=conn)
        assignments.claim(job_id, "2026-12-01T00:00:00Z", conn=conn)
        assignments.finish(job_id, assignments.DONE, conn=conn)
        assignments.mark_rolled_back(job_id, conn=conn)
    finally:
        conn.close()

    assert dumm_e._actions_for(assignments.get(job_id)) == []

# --- the setup gate is narrowly scoped ------------------------------------

@pytest.mark.parametrize("argv", [
    ["--run-scheduled"],
    ["--list-assignments"],
    ["--test-worker"],
    ["--status"],
    ["--tray"],
    ["--install-scheduler"],
    ["--remove-scheduler"],
    ["--cancel-assignment", "3"],
])
def test_headless_commands_are_never_blocked_by_setup(argv):
    """The worker and the queue commands report their own errors; a prompt would hang them."""
    args = dumm_e._parse_args(argv)

    assert dumm_e._is_interactive_conversion(args) is False


@pytest.mark.parametrize("argv", [[], ["--trunk", "BTCL TNT TRUNK"], ["deck.csv"]])
def test_a_real_conversion_run_is_gated(argv):
    assert dumm_e._is_interactive_conversion(dumm_e._parse_args(argv)) is True


# --- a partial import must not archive the sources -------------------------

def test_a_partial_import_leaves_the_inbox_original_in_place(fake, tmp_path):
    """Archiving is what makes a re-run skip a file, so a partial import must not do it.

    Otherwise the source moves to processed/ and the missing rates are never re-sent.
    """
    deck = config.INBOX_DIR / "partial.csv"
    deck.write_text("Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur\n"
                    "1201200,0.001,0.001,12,6\n"
                    "1201201,0.002,0.002,12,6\n", encoding="utf-8")
    fake.short_import = 1          # the switch silently takes only one of the two rates

    code = run(["--trunk", "BTCL TNT TRUNK", "--effective-date", "11/14/2026",
                "--out-dir", str(tmp_path)])

    assert code == 1
    assert deck.exists(), "a partial import must not archive the source file"
    assert not (config.PROCESSED_DIR / "partial.csv").exists()


def test_scheduling_failure_still_archives_the_source(fake, monkeypatch, capsys):
    """The deck is uploaded; a duplicate/queue error must not lose the inbox original."""
    deck = config.INBOX_DIR / "rates.csv"
    deck.write_text("Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur\n"
                    "1201200,0.001,0.001,12,6\n", encoding="utf-8")
    monkeypatch.setattr(dumm_e, "_needs_setup", lambda _args: False)
    monkeypatch.setattr(dumm_e, "schedule_after_upload",
                        lambda *a, **k: (_ for _ in ()).throw(ValueError("already queued")))

    code = run(["--trunk", "BTCL TNT TRUNK", "--effective-date", "12/31/2026"])

    assert code == 0
    assert not deck.exists()
    assert (config.PROCESSED_DIR / "rates.csv").exists()
    assert "not scheduled" in capsys.readouterr().out


def test_cancelled_assignment_prompt_still_archives_the_source(fake, monkeypatch, capsys):
    """Backing out of the optional assignment step must not leave an uploaded file in the inbox."""
    deck = config.INBOX_DIR / "rates.csv"
    deck.write_text("Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur\n"
                    "1201200,0.001,0.001,12,6\n", encoding="utf-8")
    monkeypatch.setattr(dumm_e, "_needs_setup", lambda _args: False)
    monkeypatch.setattr(dumm_e, "schedule_after_upload",
                        lambda *a, **k: (_ for _ in ()).throw(Cancelled()))

    code = run(["--trunk", "BTCL TNT TRUNK", "--effective-date", "11/14/2026"])

    assert code == 0
    assert not deck.exists()
    assert (config.PROCESSED_DIR / "rates.csv").exists()
    assert "assignment" in capsys.readouterr().out.lower()


# --- --version ------------------------------------------------------------

def test_version_prints_the_name_and_number(capsys):
    assert dumm_e.main(["--version"]) == 0

    out = capsys.readouterr().out
    assert "Dumm-E CLI" in out
    assert dumm_e.APP_VERSION in out


def test_version_is_one_plain_line_with_no_banner(capsys):
    """Scriptable: no box drawing, no colour codes, nothing else on stdout."""
    dumm_e.main(["--version"])

    out = capsys.readouterr().out
    assert len(out.strip().splitlines()) == 1
    assert "\033[" not in out
    assert dumm_e.console.glyphs.tl not in out


def test_status_prints_health_and_next_run(monkeypatch, capsys):
    monkeypatch.setattr(dumm_e.scheduler, "task_status", lambda: {
        "installed": True, "enabled": True, "last_run": "2026-12-08T20:00:00",
        "last_result": 0, "next_run": "2026-12-08T23:00:00",
        "interactive_only": False, "interval_minutes": 60,
    })
    monkeypatch.setattr(dumm_e.scheduler, "worker_health", lambda _status: ("ok", "ran 1h ago"))

    assert dumm_e.main(["--status"]) == 0

    out = capsys.readouterr().out
    assert "Worker:" in out
    assert "Next run:" in out
    assert "Interval:" in out


def test_status_check_failure_is_reported(monkeypatch, capsys):
    monkeypatch.setattr(dumm_e.scheduler, "task_status",
                        lambda: (_ for _ in ()).throw(RuntimeError("boom")))

    assert dumm_e.main(["--status"]) == 1
    assert "boom" in capsys.readouterr().out


def test_status_returns_nonzero_when_the_worker_is_unhealthy(monkeypatch, capsys):
    monkeypatch.setattr(dumm_e.scheduler, "task_status", lambda: None)
    monkeypatch.setattr(dumm_e.scheduler, "worker_health",
                        lambda _status: ("fail", "worker is down"))

    assert dumm_e.main(["--status"]) == 1
    assert "worker is down" in capsys.readouterr().out


def test_status_json_is_one_machine_readable_object(monkeypatch, capsys):
    monkeypatch.setattr(dumm_e.scheduler, "task_status", lambda: {
        "installed": True, "enabled": True, "last_run": "2026-12-08T20:00:00",
        "last_result": 0, "next_run": "2026-12-08T23:00:00",
        "interactive_only": False, "interval_minutes": 60,
    })
    monkeypatch.setattr(dumm_e.scheduler, "worker_health", lambda _status: ("ok", "ran 1h ago"))

    assert dumm_e.main(["--status", "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["level"] == "ok"
    assert payload["message"] == "ran 1h ago"
    assert payload["installed"] is True and payload["enabled"] is True
    assert payload["next_run"] == "2026-12-08T23:00:00"
    assert payload["interval_minutes"] == 60
    assert "next_run_local" in payload and "interval_label" in payload
    assert isinstance(payload["session_active"], bool)


def test_status_json_is_still_json_when_unhealthy(monkeypatch, capsys):
    monkeypatch.setattr(dumm_e.scheduler, "task_status", lambda: None)
    monkeypatch.setattr(dumm_e.scheduler, "worker_health",
                        lambda _status: ("fail", "worker is down"))

    assert dumm_e.main(["--status", "--json"]) == 1

    payload = json.loads(capsys.readouterr().out)
    assert payload["level"] == "fail"


def test_status_json_reports_a_check_failure(monkeypatch, capsys):
    monkeypatch.setattr(dumm_e.scheduler, "task_status",
                        lambda: (_ for _ in ()).throw(RuntimeError("boom")))

    assert dumm_e.main(["--status", "--json"]) == 1

    payload = json.loads(capsys.readouterr().out)
    assert payload["level"] == "fail"
    assert "boom" in payload["message"]


def test_version_works_without_credentials(monkeypatch, capsys):
    """It must not be gated behind the first-run setup prompt."""
    import config as cfg

    monkeypatch.setattr(cfg, "USERNAME", "")
    monkeypatch.setattr(cfg, "PASSWORD", "")

    assert dumm_e.main(["--version"]) == 0
    assert "First Run Setup" not in capsys.readouterr().out


def test_version_is_not_treated_as_a_conversion_run():
    assert dumm_e._is_interactive_conversion(dumm_e._parse_args(["--version"])) is False


# --- the headless worker logs one timestamped line -------------------------
#
# `logs/scheduler.log` is read hours later to answer "when did this run, and did it work". A
# repeating box banner cannot answer either question.

def _worker_lines(captured):
    return [line for line in captured.splitlines() if line.strip()]


def test_the_worker_skips_without_an_active_tui_or_tray(monkeypatch, capsys):
    monkeypatch.setattr("session_lock.required", lambda: True)
    monkeypatch.setattr("session_lock.is_held", lambda _path: False)
    monkeypatch.setattr(dumm_e, "Portal",
                        lambda: (_ for _ in ()).throw(AssertionError("no portal")))

    code = dumm_e.main(["--run-scheduled"])

    out = capsys.readouterr().out
    assert code == 0
    assert "skipped" in out
    assert "no active TUI/tray" in out


def test_the_worker_runs_headless_without_a_tui_or_tray(monkeypatch, capsys):
    """A Linux VPS has no tray to hold the lock; the gate must not skip every run."""
    monkeypatch.setattr("session_lock.required", lambda: False)
    monkeypatch.setattr("session_lock.is_held", lambda _path: False)
    monkeypatch.setattr(dumm_e, "Portal", lambda: _NoJobsPortal())
    monkeypatch.setattr(dumm_e, "run_due", lambda _portal: [])

    code = dumm_e.main(["--run-scheduled"])

    out = capsys.readouterr().out
    assert code == 0
    assert "nothing due" in out
    assert "skipped" not in out


def test_the_worker_run_is_one_timestamped_line(monkeypatch, capsys):
    monkeypatch.setattr(dumm_e, "Portal", lambda: _NoJobsPortal())
    monkeypatch.setattr(dumm_e, "run_due", lambda _portal: [])

    code = dumm_e.main(["--run-scheduled"])

    out = capsys.readouterr().out
    lines = _worker_lines(out)
    assert code == 0
    assert len(lines) == 1
    assert "nothing due" in lines[0]
    # 2026-12-09 03:00:01 : a date, so a stale log is obvious at a glance.
    assert lines[0][:4].isdigit() and lines[0][4] == "-"
    assert lines[0].count(":") >= 2


def test_the_worker_does_not_print_a_banner(monkeypatch, capsys):
    """A box that repeats identically on every run carries no information."""
    monkeypatch.setattr(dumm_e, "Portal", lambda: _NoJobsPortal())
    monkeypatch.setattr(dumm_e, "run_due", lambda _portal: [])

    dumm_e.main(["--run-scheduled"])

    out = capsys.readouterr().out
    assert dumm_e.console.glyphs.tl not in out
    assert "Dumm-E CLI" not in out


def test_the_worker_logs_a_login_failure_on_one_line(monkeypatch, capsys):
    import config as cfg

    monkeypatch.setattr(cfg, "USERNAME", "")
    monkeypatch.setattr(cfg, "PASSWORD", "")

    code = dumm_e.main(["--run-scheduled"])

    out = capsys.readouterr().out
    assert code == 1
    assert "failed" in out
    assert "PORTAL_USERNAME" in out
    assert len(_worker_lines(out)) == 1


def test_the_worker_logs_what_it_assigned(monkeypatch, capsys):
    monkeypatch.setattr(dumm_e, "Portal", lambda: _NoJobsPortal())
    monkeypatch.setattr(dumm_e, "run_due", lambda _portal: [
        {"status": assignments.DONE, "deck_id": 7, "trunk_name": "T"},
    ])

    code = dumm_e.main(["--run-scheduled"])

    out = capsys.readouterr().out
    assert code == 0
    assert "1 assigned" in out


def test_the_worker_logs_a_failing_job_with_its_reason(monkeypatch, capsys):
    monkeypatch.setattr(dumm_e, "Portal", lambda: _NoJobsPortal())
    monkeypatch.setattr(dumm_e, "run_due", lambda _portal: [
        {"status": assignments.FAILED, "deck_id": 7, "trunk_name": "T",
         "error": "trunk 87 is gone"},
    ])

    code = dumm_e.main(["--run-scheduled"])

    out = capsys.readouterr().out
    assert code == 1
    assert "1 failed" in out
    assert "trunk 87 is gone" in out


def test_a_retrying_job_is_reported_as_will_retry(monkeypatch, capsys):
    monkeypatch.setattr(dumm_e, "Portal", lambda: _NoJobsPortal())
    monkeypatch.setattr(dumm_e, "run_due", lambda _portal: [
        {"status": assignments.FAILED, "deck_id": 7, "trunk_name": "T",
         "error": "timeout", "will_retry": True},
    ])

    code = dumm_e.main(["--run-scheduled"])

    out = capsys.readouterr().out
    assert "1 to retry" in out
    assert code == 0          # a retry is not a terminal failure


class _NoJobsPortal:
    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

# --- the publish gate is "no errors", not "we wrote something" -------------
#
# These two are different claims. A Conversion carrying both written files and an error must not
# reach the switch; publishing is what makes a deck live.

def _error_conversion(tmp_path, *, written=True):
    """A Conversion that looks publishable by file count but carries an error."""
    paths = []
    if written:
        path = tmp_path / "deck.converted.csv"
        path.write_text("prefix,destination\n1201200,NANPA\n", encoding="utf-8")
        paths.append(path)
    return Conversion(
        written_paths=paths,
        issues=[Issue("error", "bad_rate", "a rate is not a number")],
        rows=1, merged=False, effective_date="2026-11-01",
    )


def test_an_error_blocks_publishing_even_when_files_exist(fake, tmp_path, monkeypatch):
    conv = _error_conversion(tmp_path)

    monkeypatch.setattr(dumm_e, "resolve_inputs", lambda _files: [tmp_path / "deck.csv"])
    monkeypatch.setattr(dumm_e, "choose_trunk", lambda *_a, **_k: (
        {"id": 10, "name": "BTCL TNT TRUNK"}, "BTCL"))
    monkeypatch.setattr(dumm_e, "convert_files", lambda *_a, **_k: conv)

    code = dumm_e._convert_and_upload(
        dumm_e._parse_args(["--trunk", "BTCL TNT TRUNK"]), lambda _q: "")

    assert code == 1
    assert fake.created == []          # nothing was created on the switch
    assert fake.uploaded == []


def test_an_error_is_explained_rather_than_silently_skipped(fake, tmp_path, monkeypatch, capsys):
    conv = _error_conversion(tmp_path)
    monkeypatch.setattr(dumm_e, "resolve_inputs", lambda _files: [tmp_path / "deck.csv"])
    monkeypatch.setattr(dumm_e, "choose_trunk", lambda *_a, **_k: (
        {"id": 10, "name": "BTCL TNT TRUNK"}, "BTCL"))
    monkeypatch.setattr(dumm_e, "convert_files", lambda *_a, **_k: conv)

    dumm_e._convert_and_upload(dumm_e._parse_args(["--trunk", "BTCL TNT TRUNK"]),
                               lambda _q: "")

    err = capsys.readouterr().err
    assert "conversion failed" in err
    assert "bad_rate" in err
    assert "nothing was uploaded" in err


def test_a_clean_conversion_still_publishes(fake, tmp_path, monkeypatch):
    """The stricter gate must not block the normal path."""
    conv = Conversion(
        written_paths=[_write(tmp_path, "ok.converted.csv")],
        issues=[], rows=1, merged=False, effective_date="2026-11-01")
    monkeypatch.setattr(dumm_e, "resolve_inputs", lambda _files: [tmp_path / "deck.csv"])
    monkeypatch.setattr(dumm_e, "choose_trunk", lambda *_a, **_k: (
        {"id": 10, "name": "BTCL TNT TRUNK"}, "BTCL"))
    monkeypatch.setattr(dumm_e, "convert_files", lambda *_a, **_k: conv)

    code = dumm_e._convert_and_upload(
        dumm_e._parse_args(["--trunk", "BTCL TNT TRUNK", "--no-assign"]), lambda _q: "")

    assert code == 0
    assert len(fake.created) == 1


def _write(tmp_path, name, rows=1):
    path = tmp_path / name
    path.write_text("prefix,destination\n" + "1201200,NANPA\n" * rows, encoding="utf-8")
    return path


# --- rate diff against the active deck (PROJECT_PLAN I4) --------------------

def _active_rows(count):
    return [{"prefix": f"12012{i:02d}", "inter_rate": "0.001", "intra_rate": "0.001",
             "indeterminate_rate": "0.001"} for i in range(count)]


def test_diff_is_printed_against_the_active_deck(fake, tmp_path, capsys):
    fake.deck_ids[10] = 500
    fake.rates[500] = _active_rows(5)

    code = run(base_args(tmp_path))
    out = capsys.readouterr().out

    assert code == 0
    assert "Rate Diff vs Active Deck" in out
    assert "#500" in out


def test_no_diff_flag_skips_the_active_deck_download(fake, tmp_path):
    fake.deck_ids[10] = 500
    calls = []
    fake.get_deck_rows = lambda deck_id: calls.append(deck_id) or []

    code = run(base_args(tmp_path) + ["--no-diff"])

    assert code == 0
    assert calls == []


def test_a_short_deck_warns_it_may_be_a_delta(fake, tmp_path, capsys):
    fake.deck_ids[10] = 500
    fake.rates[500] = _active_rows(20)          # ANI converts 13 prefixes, so ~65%

    code = run(base_args(tmp_path))
    out = capsys.readouterr().out

    assert code == 0
    assert "delta_as_full" in out


# --- per-trunk billing cycle (§4.2) ----------------------------------------

def test_the_billing_cycle_is_remembered_per_trunk(fake, tmp_path, answer):
    bare = tmp_path / "bare.csv"
    bare.write_text("Prefix,Inter Rate,Intra Rate\n1201200,0.0012,0.0012\n", encoding="utf-8")
    answer("6/6")
    code = run([str(bare), "--trunk", "BTCL TNT TRUNK", "--effective-date", "12/31/2028",
                "--out-dir", str(tmp_path), "--no-assign"])

    assert code == 0
    assert state.get("billing_cycle:BTCL TNT TRUNK") == "6/6"


# --- run-log export (§4.1) --------------------------------------------------

def test_assignments_menu_offers_run_log_export():
    labels = [label for label, _ in dumm_e.ASSIGNMENTS_MENU]

    assert "Export run log (CSV)" in labels


def test_export_run_log_prints_the_written_paths(capsys):
    dumm_e._export_run_log()

    out = capsys.readouterr().out
    assert "Run Log Exported" in out
    assert "assignments.csv" in out
    assert "deck_responses.csv" in out


def test_perform_dispatches_the_export_action(monkeypatch):
    calls = []
    monkeypatch.setattr(dumm_e, "_export_run_log", lambda: calls.append(True))

    assert dumm_e._perform(("assignments", "export"), lambda _q: "") is True
    assert calls == [True]


def test_worker_flag_runs_the_continuous_loop(monkeypatch):
    import daemon as daemon_module

    calls = []
    monkeypatch.setattr(daemon_module, "run_forever", lambda: calls.append(True) or 0)

    assert dumm_e.main(["--worker"]) == 0
    assert calls == [True]

