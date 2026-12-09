"""The pipeline's named steps, tested without going through convert_files."""
import pathlib
import sys

import pandas as pd
import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

from domain import MissingInput, UnknownLayout
from pipeline import (
    _billing_config,
    _merge_if_needed,
    _read_one,
    _resolve_effective_date,
    _stamp,
    _write,
    convert_files,
)

FIXTURES = pathlib.Path(__file__).parent / "fixtures"
ANI = FIXTURES / "ANI_10_28_2026_rates.csv"
BLC = FIXTURES / "BLC_Platinum_Plus_Q3_2026_11_02.csv"


def no_ask(question):
    raise AssertionError(f"unexpected prompt: {question}")


def confirm_yes(question):
    """Confirm the flag-vs-file prompt, but refuse any other unexpected prompt."""
    if "--effective-date" in question and "use " in question:
        return "y"
    raise AssertionError(f"unexpected prompt: {question}")


def dated(tmp_path, name, prefix, date):
    path = tmp_path / name
    path.write_text("Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur,Effective Date\n"
                    f"{prefix},0.001,0.001,12,6,{date}\n", encoding="utf-8")
    return path


def frame(*prefixes):
    return pd.DataFrame({
        "prefix": list(prefixes), "destination": ["NANPA"] * len(prefixes),
        "inter_rate": ["0.001"] * len(prefixes), "intra_rate": ["0.001"] * len(prefixes),
        "indeterminate_rate": ["0.001"] * len(prefixes), "connect_fee": ["0"] * len(prefixes),
        "init_duration": ["12"] * len(prefixes), "increment": ["6"] * len(prefixes),
        "grace_time": [""] * len(prefixes), "effective_date": [""] * len(prefixes),
    }, dtype=str)


# --- reading ---------------------------------------------------------------

def test_read_one_maps_a_known_carrier_layout():
    assert len(_read_one(ANI)) > 0


def test_read_one_refuses_an_unknown_suffix(tmp_path):
    odd = tmp_path / "deck.txt"
    odd.write_text("Prefix,Inter Rate,Intra Rate\n1201200,0.001,0.001\n", encoding="utf-8")

    with pytest.raises(ValueError, match="unsupported file type"):
        _read_one(odd)


def test_read_one_refuses_a_layout_it_cannot_map(tmp_path):
    odd = tmp_path / "odd.csv"
    odd.write_text("Foo,Bar,Baz\n1,2,3\n", encoding="utf-8")

    with pytest.raises(UnknownLayout) as caught:
        _read_one(odd)

    message = str(caught.value)
    assert "Foo, Bar, Baz" in message
    assert "Expected one of" in message
    assert "Prefix / Dialcode / NPANXX" in message


# --- billing cycle ---------------------------------------------------------

def test_billing_config_is_empty_when_the_file_supplies_the_cycle():
    assert _billing_config([_read_one(ANI)], None, no_ask) == {}


def test_billing_config_uses_the_flag_without_prompting():
    bare = pd.DataFrame({"Prefix": ["1201200"], "Inter Rate": ["0.001"], "Intra Rate": ["0.001"]})

    assert _billing_config([bare], "6/1", no_ask) == {
        "default_init_duration": 6, "default_increment": 1}


def test_billing_config_prompts_only_when_the_flag_is_absent():
    bare = pd.DataFrame({"Prefix": ["1201200"], "Inter Rate": ["0.001"], "Intra Rate": ["0.001"]})
    asked = []

    config_ = _billing_config([bare], None, lambda q: asked.append(q) or "6/1")

    assert any("billing" in q for q in asked)
    assert config_["default_init_duration"] == 6


def test_billing_config_without_a_prompt_is_a_missing_input():
    bare = pd.DataFrame({"Prefix": ["1201200"], "Inter Rate": ["0.001"], "Intra Rate": ["0.001"]})

    with pytest.raises(MissingInput):
        _billing_config([bare], None, None)


def test_billing_config_accepts_preset_menu_selection():
    bare = pd.DataFrame({"Prefix": ["1201200"], "Inter Rate": ["0.001"], "Intra Rate": ["0.001"]})

    assert _billing_config([bare], None, lambda _q: "1") == {
        "default_init_duration": 12, "default_increment": 6}
    assert _billing_config([bare], None, lambda _q: "2") == {
        "default_init_duration": 6, "default_increment": 6}


def test_billing_config_custom_selection_uses_default_or_custom_value():
    bare = pd.DataFrame({"Prefix": ["1201200"], "Inter Rate": ["0.001"], "Intra Rate": ["0.001"]})

    replies_default = iter(["3", ""])
    assert _billing_config([bare], None, lambda _q: next(replies_default)) == {
        "default_init_duration": 12, "default_increment": 6}

    replies_custom = iter(["3", "30/6"])
    assert _billing_config([bare], None, lambda _q: next(replies_custom)) == {
        "default_init_duration": 30, "default_increment": 6}


# --- merging ---------------------------------------------------------------

def test_single_file_is_never_merged_or_prompted():
    frames, merged = _merge_if_needed([frame("1201200")], None, no_ask)

    assert merged is False and len(frames) == 1


def test_merge_flag_true_concatenates():
    frames, merged = _merge_if_needed([frame("1201200"), frame("1201201")], True, no_ask)

    assert merged is True
    assert len(frames) == 1 and len(frames[0]) == 2


def test_merge_flag_false_keeps_files_apart():
    frames, merged = _merge_if_needed([frame("1201200"), frame("1201201")], False, no_ask)

    assert merged is False and len(frames) == 2


@pytest.mark.parametrize("reply,expected", [("y", True), ("yes", True), ("Y", True),
                                            ("n", False), ("", False), ("nope", False)])
def test_merge_prompt_answers(reply, expected):
    _, merged = _merge_if_needed([frame("1201200"), frame("1201201")], None, lambda _q: reply)

    assert merged is expected


# --- effective date --------------------------------------------------------

def test_flag_wins_over_the_file_date_after_confirmation(tmp_path):
    result = convert_files([BLC], ask=confirm_yes, out_dir=tmp_path, billing_cycle="12/6",
                           effective_date="12/25/2026")

    assert result.effective_date == "2026-12-25"


def test_a_rejected_flag_confirmation_aborts(tmp_path):
    with pytest.raises(ValueError, match="not confirmed"):
        convert_files([BLC], ask=lambda _q: "n", out_dir=tmp_path, billing_cycle="12/6",
                      effective_date="12/25/2026")


def test_flag_disagreement_headless_is_a_clear_error(tmp_path):
    with pytest.raises(ValueError, match="differs from --effective-date"):
        convert_files([BLC], ask=None, out_dir=tmp_path, billing_cycle="12/6",
                      effective_date="12/25/2026")


def test_flag_and_file_date_agree_without_a_prompt(tmp_path):
    result = convert_files([BLC], ask=no_ask, out_dir=tmp_path, billing_cycle="12/6",
                           effective_date="11/2/2026")

    assert result.effective_date == "2026-11-02"


def test_several_dates_stop_when_headless(tmp_path):
    first = dated(tmp_path, "a.csv", "1201200", "11/1/2026")
    second = dated(tmp_path, "b.csv", "1201201", "11/2/2026")

    with pytest.raises(MissingInput, match="several effective dates"):
        convert_files([first, second], ask=None, out_dir=tmp_path, merge=False)


def test_several_dates_are_put_to_the_human(tmp_path):
    first = dated(tmp_path, "a.csv", "1201200", "11/1/2026")
    second = dated(tmp_path, "b.csv", "1201201", "11/2/2026")

    result = convert_files([first, second], ask=lambda _q: "1", out_dir=tmp_path, merge=False)

    assert result.effective_date == "2026-11-01"


def test_several_dates_with_a_flag_require_confirmation(tmp_path):
    first = dated(tmp_path, "a.csv", "1201200", "11/1/2026")
    second = dated(tmp_path, "b.csv", "1201201", "11/2/2026")

    result = convert_files([first, second], ask=confirm_yes, out_dir=tmp_path, merge=False,
                           effective_date="12/25/2026")

    assert result.effective_date == "2026-12-25"


def test_unparseable_carrier_date_is_prompted(tmp_path):
    source = dated(tmp_path, "tbd.csv", "1201200", "TBD")

    result = convert_files([source], ask=lambda _q: "11/14/2026", out_dir=tmp_path)

    assert result.effective_date == "2026-11-14"


def test_unparseable_carrier_date_uses_the_flag(tmp_path):
    source = dated(tmp_path, "tbd.csv", "1201200", "TBD")

    result = convert_files([source], ask=no_ask, out_dir=tmp_path,
                           effective_date="12/25/2026")

    assert result.effective_date == "2026-12-25"


def test_unparseable_carrier_date_needs_a_flag_when_headless(tmp_path):
    source = dated(tmp_path, "tbd.csv", "1201200", "TBD")

    with pytest.raises(MissingInput):
        convert_files([source], ask=None, out_dir=tmp_path)


def test_partially_blank_dates_are_warned_and_resolved(tmp_path):
    source = tmp_path / "partial.csv"
    source.write_text("Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur,Effective Date\n"
                      "1201200,0.001,0.001,12,6,11/1/2026\n"
                      "1201201,0.002,0.002,12,6,\n", encoding="utf-8")

    result = convert_files([source], ask=no_ask, out_dir=tmp_path)

    assert result.effective_date == "2026-11-01"
    assert any(issue.code == "partial_effective_date" for issue in result.issues)


def test_file_date_is_used_when_no_flag_is_given(tmp_path):
    result = convert_files([BLC], ask=no_ask, out_dir=tmp_path, billing_cycle="12/6")

    assert result.effective_date == "2026-11-02"


def test_prompt_is_the_last_resort(tmp_path):
    source = tmp_path / "nodate.csv"
    source.write_text("Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur\n"
                      "1201200,0.0005,0.0009,12,6\n", encoding="utf-8")

    resolved = _resolve_effective_date([_read_one(source)], None, lambda _q: "11/14/2026")

    assert resolved == "2026-11-14"


def test_effective_date_prompt_reprompts_on_invalid_input(tmp_path, capsys):
    source = tmp_path / "nodate.csv"
    source.write_text("Prefix,Inter Rate,Intra Rate,Min Dur,Inc Dur\n"
                      "1201200,0.0005,0.0009,12,6\n", encoding="utf-8")
    replies = iter(["bad-date", "11/14/2026"])

    resolved = _resolve_effective_date([_read_one(source)], None, lambda _q: next(replies))

    assert resolved == "2026-11-14"
    assert "date must look like" in capsys.readouterr().out


def test_unparseable_flag_is_a_value_error(tmp_path):
    with pytest.raises(ValueError, match="effective date must be a date"):
        convert_files([BLC], ask=no_ask, out_dir=tmp_path, billing_cycle="12/6",
                      effective_date="whenever")


# --- stamping and writing --------------------------------------------------

def test_stamp_writes_the_date_into_every_row():
    frames = _stamp([frame("1201200", "1201201")], "2026-11-14")

    assert set(frames[0]["effective_date"]) == {"2026-11-14"}


def test_write_names_one_file_per_source(tmp_path):
    written = _write([frame("1201200"), frame("1201201")],
                     [tmp_path / "a.csv", tmp_path / "b.csv"], False, tmp_path / "out")

    assert [p.name for p in written] == ["a.converted.csv", "b.converted.csv"]
    assert all(p.exists() for p in written)


def test_write_disambiguates_duplicate_stems_without_overwriting(tmp_path):
    written = _write([frame("1201200"), frame("1201201")],
                     [tmp_path / "d1" / "rates.csv", tmp_path / "d2" / "rates.csv"],
                     False, tmp_path / "out")

    assert [p.name for p in written] == ["rates.converted.csv", "rates_2.converted.csv"]
    assert "1201200" in written[0].read_text(encoding="utf-8")
    assert "1201201" in written[1].read_text(encoding="utf-8")


def test_write_names_a_merged_file_after_the_first_source(tmp_path):
    written = _write([frame("1201200")], [tmp_path / "a.csv", tmp_path / "b.csv"],
                     True, tmp_path / "out")

    assert [p.name for p in written] == ["a_merged.converted.csv"]


def test_write_creates_the_output_folder(tmp_path):
    target = tmp_path / "deep" / "nested"

    written = _write([frame("1201200")], [tmp_path / "a.csv"], False, target)

    assert written[0].parent == target and written[0].exists()


def test_written_header_is_exactly_the_template(tmp_path):
    result = convert_files([ANI], ask=no_ask, out_dir=tmp_path, billing_cycle="12/6",
                           effective_date="10/29/2026")

    header = result.written_paths[0].read_text(encoding="utf-8").splitlines()[0]
    from mapper import TEMPLATE_COLUMNS

    assert header == ",".join(TEMPLATE_COLUMNS)


# --- ambiguity is settled by the human, through the real picker ------------

def test_an_interactive_run_asks_which_file_in_a_zip(tmp_path):
    """The chooser must be wired to ask_choice, not invented separately."""
    import zipfile

    archive = tmp_path / "deck.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("first.csv", "Prefix,Inter Rate,Intra Rate\n1201200,0.001,0.001\n")
        zf.writestr("second.csv", "Prefix,Inter Rate,Intra Rate\n1301300,0.002,0.002\n")

    asked = []

    class Ask:
        def select(self, question, options, **_kwargs):
            asked.append((question, list(options)))
            return "second.csv"

        def __call__(self, _question):
            return ""

    result = convert_files([archive], billing_cycle="12/6", effective_date="11/1/2026",
                           ask=Ask(), out_dir=tmp_path / "out")

    assert asked, "the zip ambiguity was never put to the human"
    assert asked[0][1] == ["first.csv", "second.csv"]
    written = result.written_paths[0].read_text(encoding="utf-8")
    assert "1301300" in written          # the file the human chose


def test_a_headless_run_stops_on_an_ambiguous_zip(tmp_path):
    """No ask callback: refuse rather than upload a guess."""
    import zipfile

    archive = tmp_path / "deck.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("a.csv", "Prefix,Inter Rate,Intra Rate\n1201200,0.001,0.001\n")
        zf.writestr("b.csv", "Prefix,Inter Rate,Intra Rate\n1301300,0.002,0.002\n")

    with pytest.raises(UnknownLayout, match="a.csv"):
        convert_files([archive], billing_cycle="12/6", effective_date="11/1/2026",
                      out_dir=tmp_path / "out")
