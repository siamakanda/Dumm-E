"""Offline tests for the conversion pipeline (no network, no portal)."""
import pathlib
import sys

import pandas as pd
import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import config
import state
from pipeline import (
    UnknownLayout,
    build_deck_name,
    convert_files,
    needs_billing_cycle,
    parse_billing_cycle,
)

FIXTURES = pathlib.Path(__file__).parent / "fixtures"
ANI = FIXTURES / "ANI_10_28_2026_rates.csv"
BLC = FIXTURES / "BLC_Platinum_Plus_Q3_2026_11_02.csv"
DIAL = FIXTURES / "DIAL WORLD  Prefix_6060 11_01_2026.csv"
FRACTEL = FIXTURES / "Fractel-2026-11-01-CVDeluxe-Domestic.csv"
CONVO = FIXTURES / "RATES-CONVO_2020_NPANXX_12_6-2026-11-01.csv"

ALL_FIXTURES = [ANI, BLC, DIAL, FRACTEL, CONVO]


def read(path):
    return pd.read_csv(path, dtype=str, keep_default_na=False)


def no_ask(question):
    raise AssertionError(f"unexpected prompt: {question}")


def confirm_yes(question):
    """Confirm the flag-vs-file prompt, but refuse any other unexpected prompt."""
    if "--effective-date" in question and "use " in question:
        return "y"
    raise AssertionError(f"unexpected prompt: {question}")


# --- deck name & billing cycle ---------------------------------------------

def test_build_deck_name_strips_trunk_and_formats_date():
    assert build_deck_name("BTCL TNT TRUNK", "2026-11-14") == "BTCL TNT 11/14/2026"
    assert build_deck_name("USA CONVO (C)", "11/14/2026") == "USA CONVO (C) 11/14/2026"
    assert build_deck_name("BTCL TNT TRUNK", "") is None


@pytest.mark.parametrize("text,expected", [
    ("12/6", (12, 6)),
    (" 6 / 6 ", (6, 6)),
    ((1, 1), (1, 1)),
])
def test_parse_billing_cycle(text, expected):
    assert parse_billing_cycle(text) == expected


@pytest.mark.parametrize("bad", ["", "12-6", "0/6", "12/0", "a/b"])
def test_parse_billing_cycle_rejects_garbage(bad):
    with pytest.raises(ValueError):
        parse_billing_cycle(bad)


# --- needs_billing_cycle ----------------------------------------------------

def test_needs_billing_cycle_detects_missing_columns(tmp_path):
    bare = tmp_path / "bare.csv"
    bare.write_text("Prefix,Inter Rate,Intra Rate\n1201200,0.001,0.001\n", encoding="utf-8")
    assert needs_billing_cycle(pd.read_csv(bare, dtype=str)) is True

    complete = tmp_path / "complete.csv"
    complete.write_text("Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur\n"
                        "1201200,0.001,0.001,12,6\n", encoding="utf-8")
    assert needs_billing_cycle(pd.read_csv(complete, dtype=str)) is False


# --- conversion per fixture -------------------------------------------------

def test_all_fixtures_convert_and_write(tmp_path):
    for path in ALL_FIXTURES:
        result = convert_files([path], ask=confirm_yes, out_dir=tmp_path,
                               billing_cycle="12/6", effective_date="11/1/2026")
        assert result.written_paths, path.name
        assert not any(issue.level == "error" for issue in result.issues), path.name
        frame = read(result.written_paths[0])
        assert list(frame.columns) == [*config_template_columns()]
        assert set(frame["destination"]) == {"NANPA"}, path.name


def config_template_columns():
    from mapper import TEMPLATE_COLUMNS

    return TEMPLATE_COLUMNS


def test_blc_verified_expectation(tmp_path):
    result = convert_files([BLC], ask=no_ask, out_dir=tmp_path,
                           billing_cycle="12/6", effective_date="11/2/2026")
    frame = read(result.written_paths[0]).set_index("prefix")

    assert frame.loc["1201200"].tolist()[:8] == [
        "NANPA", "0.0012", "0.0012", "0.0012", "0", "12", "6", ""]
    assert frame.loc["1201201", "inter_rate"] == "0.00234"
    assert frame.loc["1201202", "inter_rate"] == "0.0012"


def test_convo_equals_dial_world_on_shared_prefixes(tmp_path):
    convo = read(convert_files([CONVO], ask=no_ask, out_dir=tmp_path,
                               billing_cycle="12/6", effective_date="11/1/2026").written_paths[0])
    dial = read(convert_files([DIAL], ask=no_ask, out_dir=tmp_path,
                              billing_cycle="12/6", effective_date="11/1/2026").written_paths[0])
    convo = convo.set_index("prefix")
    dial = dial.set_index("prefix")
    shared = set(convo.index) & set(dial.index)
    assert shared
    for prefix in shared:
        assert convo.loc[prefix, "inter_rate"] == dial.loc[prefix, "inter_rate"]
        assert convo.loc[prefix, "intra_rate"] == dial.loc[prefix, "intra_rate"]


# --- interactivity ----------------------------------------------------------

def test_billing_cycle_is_prompted_when_missing(tmp_path):
    source = tmp_path / "bare.csv"
    source.write_text("Prefix,Inter Rate,Intra Rate\n1201200,0.0005,0.0009\n", encoding="utf-8")

    asked = []

    def ask(question):
        asked.append(question)
        return "6/1" if "billing" in question else "11/2/2026"

    result = convert_files([source], ask=ask, out_dir=tmp_path)

    assert any("billing" in q for q in asked)
    frame = read(result.written_paths[0])
    assert frame.iloc[0]["init_duration"] == "6"
    assert frame.iloc[0]["increment"] == "1"


def test_effective_date_prompt_when_absent(tmp_path):
    source = tmp_path / "nodate.csv"
    source.write_text("Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur\n"
                      "1201200,0.0005,0.0009,12,6\n", encoding="utf-8")

    def ask(question):
        assert "effective date" in question
        return "11/14/2026"

    result = convert_files([source], ask=ask, out_dir=tmp_path)

    assert result.effective_date == "2026-11-14"
    frame = read(result.written_paths[0])
    assert frame.iloc[0]["effective_date"] == "2026-11-14"


# --- merging ----------------------------------------------------------------

def test_merge_combines_disjoint_files(tmp_path):
    one = tmp_path / "one.csv"
    one.write_text("Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur\n1201200,0.001,0.001,12,6\n",
                   encoding="utf-8")
    two = tmp_path / "two.csv"
    two.write_text("Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur\n1201201,0.002,0.002,12,6\n",
                   encoding="utf-8")

    result = convert_files([one, two], ask=no_ask, merge=True, out_dir=tmp_path,
                           effective_date="11/1/2026")

    assert result.merged is True
    assert len(result.written_paths) == 1
    frame = read(result.written_paths[0])
    assert sorted(frame["prefix"]) == ["1201200", "1201201"]


def test_merge_duplicate_prefix_blocks(tmp_path):
    frame_text = "Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur\n1201200,0.001,0.001,12,6\n"
    one = tmp_path / "a.csv"
    one.write_text(frame_text, encoding="utf-8")
    two = tmp_path / "b.csv"
    two.write_text(frame_text, encoding="utf-8")

    result = convert_files([one, two], ask=no_ask, merge=True, out_dir=tmp_path,
                           effective_date="11/1/2026")

    assert result.written_paths == []
    assert any(issue.code == "duplicate_prefix" for issue in result.issues)


def test_no_merge_writes_one_file_per_input(tmp_path):
    one = tmp_path / "one.csv"
    one.write_text("Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur\n1201200,0.001,0.001,12,6\n",
                   encoding="utf-8")
    two = tmp_path / "two.csv"
    two.write_text("Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur\n1201201,0.002,0.002,12,6\n",
                   encoding="utf-8")

    result = convert_files([one, two], ask=no_ask, merge=False, out_dir=tmp_path,
                           effective_date="11/1/2026")

    assert len(result.written_paths) == 2


def test_merge_is_prompted(tmp_path):
    one = tmp_path / "one.csv"
    one.write_text("Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur\n1201200,0.001,0.001,12,6\n",
                   encoding="utf-8")
    two = tmp_path / "two.csv"
    two.write_text("Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur\n1201201,0.002,0.002,12,6\n",
                   encoding="utf-8")

    result = convert_files([one, two], ask=lambda q: "y", out_dir=tmp_path,
                           effective_date="11/1/2026")

    assert result.merged is True


# --- failure modes ----------------------------------------------------------

def test_unknown_layout_raises(tmp_path):
    source = tmp_path / "odd.csv"
    source.write_text("Foo,Bar,Baz\n1,2,3\n", encoding="utf-8")

    with pytest.raises(UnknownLayout):
        convert_files([source], ask=no_ask, out_dir=tmp_path)


def test_validation_error_writes_nothing(tmp_path):
    source = tmp_path / "bad.csv"
    source.write_text("Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur\n1201200,abc,0.001,12,6\n",
                      encoding="utf-8")

    result = convert_files([source], ask=no_ask, out_dir=tmp_path)

    assert result.written_paths == []
    assert any(issue.level == "error" for issue in result.issues)


def test_written_file_header_is_exact(tmp_path):
    result = convert_files([ANI], ask=no_ask, out_dir=tmp_path,
                           billing_cycle="12/6", effective_date="10/29/2026")
    header = result.written_paths[0].read_text(encoding="utf-8").splitlines()[0]

    assert header == ",".join(config_template_columns())



# --- the billing cycle is remembered ---------------------------------------
#
# It is the most-seen prompt: every carrier file missing init/increment asks for it. Forgetting
# the previous answer makes the same question reappear on every run.

class RecordingAsk:
    """Captures what the picker was offered, and answers with a preset."""

    def __init__(self, answer):
        self.answer = answer
        self.questions = []

    def select(self, question, options, **kwargs):
        self.questions.append({
            "question": question,
            "options": list(options),
            "custom_default": kwargs.get("custom_default"),
        })
        return self.answer

    def __call__(self, _question):
        return ""


# BLC has no init/increment columns, so the cycle must be asked for. (ANI supplies both, which
# is why it is the wrong fixture here.)
BARE = BLC


def test_the_chosen_billing_cycle_is_saved(tmp_path):
    convert_files([BARE], ask=RecordingAsk("6/6"), effective_date="11/2/2026", out_dir=tmp_path)

    assert state.get("billing_cycle") == "6/6"


def test_a_repeat_run_prefills_the_remembered_cycle(tmp_path):
    convert_files([BARE], ask=RecordingAsk("6/6"), effective_date="11/2/2026", out_dir=tmp_path)
    ask = RecordingAsk("6/6")

    convert_files([BARE], ask=ask, effective_date="11/2/2026", out_dir=tmp_path)

    offered = ask.questions[0]
    assert offered["options"][0] == "6/6"
    assert offered["custom_default"] == "6/6"


def test_the_remembered_cycle_leads_the_list_once(tmp_path):
    state.set_value("billing_cycle", "12/6")
    ask = RecordingAsk("12/6")

    convert_files([BARE], ask=ask, effective_date="11/2/2026", out_dir=tmp_path)

    options = ask.questions[0]["options"]
    assert options.count("12/6") == 1
    assert options[0] == "12/6"


def test_a_remembered_custom_cycle_is_offered_too(tmp_path):
    """A cycle the human typed themselves must come back, not just the built-in presets."""
    state.set_value("billing_cycle", "1/1")
    ask = RecordingAsk("1/1")

    convert_files([BARE], ask=ask, effective_date="11/2/2026", out_dir=tmp_path)

    assert ask.questions[0]["options"][0] == "1/1"


def test_a_corrupt_remembered_cycle_is_ignored(tmp_path):
    state.set_value("billing_cycle", "rubbish")
    ask = RecordingAsk("12/6")

    convert_files([BARE], ask=ask, effective_date="11/2/2026", out_dir=tmp_path)

    assert "rubbish" not in ask.questions[0]["options"]
    assert ask.questions[0]["custom_default"] == "12/6"


def test_an_explicit_flag_is_not_replaced_by_the_remembered_value(tmp_path):
    """--billing-cycle must win, or automation would silently drift."""
    state.set_value("billing_cycle", "12/6")

    result = convert_files([BARE], billing_cycle="1/1", effective_date="11/2/2026",
                           out_dir=tmp_path)

    written = pd.read_csv(result.written_paths[0], dtype=str)
    assert set(written["init_duration"]) == {"1"}
    assert set(written["increment"]) == {"1"}
    assert state.get("billing_cycle") == "12/6"      # a flag-driven run learns nothing


def test_no_prompt_when_the_file_supplies_the_cycle(tmp_path):
    """A complete file must not remember anything: there was no choice to make."""
    state.set_value("billing_cycle", "12/6")
    complete = tmp_path / "complete.csv"
    complete.write_text("Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur\n"
                        "1201200,0.001,0.001,6,6\n", encoding="utf-8")

    convert_files([complete], effective_date="11/1/2026", out_dir=tmp_path)

    assert state.get("billing_cycle") == "12/6"


# --- per-trunk memory ------------------------------------------------------

def test_each_trunk_remembers_its_own_cycle(tmp_path):
    convert_files([BARE], ask=RecordingAsk("6/6"), effective_date="11/2/2026",
                  out_dir=tmp_path, trunk_key="BTCL TNT TRUNK")

    ask = RecordingAsk("12/6")
    convert_files([BARE], ask=ask, effective_date="11/2/2026",
                  out_dir=tmp_path, trunk_key="USA CONVO (C)")

    assert ask.questions[0]["options"][0] == "12/6"          # a different trunk is not taught 6/6
    assert state.get("billing_cycle:BTCL TNT TRUNK") == "6/6"
    assert state.get("billing_cycle") is None


def test_the_same_trunk_is_prefilled_with_its_own_cycle(tmp_path):
    convert_files([BARE], ask=RecordingAsk("6/6"), effective_date="11/2/2026",
                  out_dir=tmp_path, trunk_key="BTCL TNT TRUNK")
    ask = RecordingAsk("6/6")

    convert_files([BARE], ask=ask, effective_date="11/2/2026",
                  out_dir=tmp_path, trunk_key="BTCL TNT TRUNK")

    assert ask.questions[0]["options"][0] == "6/6"
    assert ask.questions[0]["custom_default"] == "6/6"


def test_an_unseen_trunk_falls_back_to_the_global_cycle(tmp_path):
    state.set_value("billing_cycle", "6/6")
    ask = RecordingAsk("6/6")

    convert_files([BARE], ask=ask, effective_date="11/2/2026",
                  out_dir=tmp_path, trunk_key="NEW TRUNK")

    assert ask.questions[0]["options"][0] == "6/6"


def test_a_per_trunk_answer_leaves_the_global_value_alone(tmp_path):
    state.set_value("billing_cycle", "12/6")

    convert_files([BARE], ask=RecordingAsk("6/6"), effective_date="11/2/2026",
                  out_dir=tmp_path, trunk_key="BTCL TNT TRUNK")

    assert state.get("billing_cycle") == "12/6"
    assert state.get("billing_cycle:BTCL TNT TRUNK") == "6/6"


def test_an_explicit_flag_does_not_teach_any_trunk(tmp_path):
    result = convert_files([BARE], billing_cycle="1/1", effective_date="11/2/2026",
                           out_dir=tmp_path, trunk_key="BTCL TNT TRUNK")

    written = pd.read_csv(result.written_paths[0], dtype=str)
    assert set(written["init_duration"]) == {"1"}
    assert state.get("billing_cycle:BTCL TNT TRUNK") is None
