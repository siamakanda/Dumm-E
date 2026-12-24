"""Offline conversion tests for M2 (cleaner + mapper + validator + convert CLI)."""
import pathlib
import sys
import zipfile

import pandas as pd
import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

from cleaner import read_clean
from domain import UnknownLayout
from mapper import TEMPLATE_COLUMNS, normalize_prefix, parse_effective_date, to_template
from validator import has_errors, validate

FIXTURES = pathlib.Path(__file__).parent / "fixtures"
ANI = FIXTURES / "ANI_10_28_2026_rates.csv"
BLC = FIXTURES / "BLC_Platinum_Plus_Q3_2026_11_02.csv"
DIAL = FIXTURES / "DIAL WORLD  Prefix_6060 11_01_2026.csv"
FRACTEL = FIXTURES / "Fractel-2026-11-01-CVDeluxe-Domestic.csv"
CONVO = FIXTURES / "RATES-CONVO_2020_NPANXX_12_6-2026-11-01.csv"

ALL_FIXTURES = [ANI, BLC, DIAL, FRACTEL, CONVO]


def convert(path, trunk_config=None):
    return to_template(read_clean(path), trunk_config)


def by_prefix(df):
    return {str(row[0]): row for row in df.itertuples(index=False, name=None)}


# --- cleaner ---------------------------------------------------------------

def test_bom_stripped():
    df = read_clean(CONVO)
    assert list(df.columns)[0] == "Name"
    assert to_template(df).iloc[0]["prefix"] == "1368200"


def test_blank_rows_removed():
    expected = {ANI: 13, BLC: 5, DIAL: 13, FRACTEL: 12, CONVO: 12}
    for path, count in expected.items():
        assert len(convert(path)) == count, path.name


def test_fractel_hash_header_detected():
    df = read_clean(FRACTEL)
    assert list(df.columns) == [
        "Code", "Interstate", "Intrastate", "Indeterminate", "Destination", "EffectiveDateUTC",
    ]


def test_zip_input(tmp_path):
    text = "Prefix,Inter Rate,Intra Rate\n1201200,0.0005,0.0009\n"
    archive = tmp_path / "deck.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("rates/deck.csv", text)
    row = by_prefix(convert(archive))["1201200"]
    assert row[4] == "0.0009"


def test_zip_skips_macos_metadata_entries(tmp_path):
    text = "Prefix,Inter Rate,Intra Rate\n1201200,0.0005,0.0009\n"
    archive = tmp_path / "deck.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("__MACOSX/._deck.csv", b"\x00\x05\x16\x07junk")
        zf.writestr("._deck.csv", b"\x00\x05\x16\x07junk")
        zf.writestr("deck.csv", text)
    row = by_prefix(convert(archive))["1201200"]
    assert row[4] == "0.0009"


def test_xlsx_input(tmp_path):
    frame = pd.DataFrame([["1201200", "0.0005", "0.0009"]],
                         columns=["Prefix", "Inter Rate", "Intra Rate"])
    path = tmp_path / "deck.xlsx"
    frame.to_excel(path, index=False)
    row = by_prefix(convert(path))["1201200"]
    assert row[2] == "0.0005" and row[4] == "0.0009"


# --- mapper ----------------------------------------------------------------

def test_header_equals_template():
    for path in ALL_FIXTURES:
        assert list(convert(path).columns) == TEMPLATE_COLUMNS, path.name


def test_blc_verified_expectation():
    rows = by_prefix(convert(BLC))
    verified = {
        "1201200": "1201200,NANPA,0.0012,0.0012,0.0012,0,12,6,,",
        "1201201": "1201201,NANPA,0.00234,0.00234,0.00234,0,12,6,,",
        "1201202": "1201202,NANPA,0.0012,0.0012,0.0012,0,12,6,,",
    }
    for prefix, expected in verified.items():
        row = rows[prefix]
        assert ",".join(row[:9]) + "," == expected
        assert row[9] == "2026-11-02"


def test_convo_equals_dial_world_on_shared_prefixes():
    convo, dial = by_prefix(convert(CONVO)), by_prefix(convert(DIAL))
    shared = set(convo) & set(dial)
    assert shared
    for prefix in shared:
        assert convo[prefix][0] == dial[prefix][0]
        assert convo[prefix][2:4] == dial[prefix][2:4]


def test_fractel_row_and_defaults():
    row = by_prefix(convert(FRACTEL))["1201200"]
    assert row[1] == "NANPA"
    assert row[2] == "0.001174" and row[3] == "0.00132" and row[4] == "0.001335"
    assert row[5] == "0" and row[6] == "12" and row[7] == "6"
    assert row[8] == ""
    assert row[9] == "2026-11-01"


def test_destination_always_nanpa():
    for path in ALL_FIXTURES:
        assert set(convert(path)["destination"]) == {"NANPA"}, path.name


def test_rates_stay_exact_strings():
    rows = by_prefix(convert(ANI))
    assert rows["1201200"][2] == "0.0013"
    assert rows["1201202"][2] == "0.0005"
    assert rows["1201203"][2] == "0.001"


def test_ani_defaults_and_grace_and_no_date():
    row = by_prefix(convert(ANI))["1201200"]
    assert row[5] == "0"            # connect fee present
    assert row[6] == "12" and row[7] == "6"
    assert row[8] == "0"            # grace time present
    assert row[9] == ""             # no date column -> blank


def test_indeterminate_is_max_when_missing(tmp_path):
    path = tmp_path / "two_cols.csv"
    path.write_text("Prefix,Inter Rate,Intra Rate\n1201200,0.0005,0.0009\n1201201,0.0030,0.0010\n",
                    encoding="utf-8")
    rows = by_prefix(convert(path))
    assert rows["1201200"][4] == "0.0009"   # intra larger, original text
    assert rows["1201201"][4] == "0.0030"   # inter larger, original text kept


@pytest.mark.parametrize("text,expected", [
    ("11/2/2026", "2026-11-02"),
    ("11/1/2026", "2026-11-01"),
    ("11/1/2026 0:00", "2026-11-01"),
    ("2026-11-01 00:00:00", "2026-11-01"),
    ("11/2/26", "2026-11-02"),
    ("", ""),
])
def test_parse_effective_date(text, expected):
    assert parse_effective_date(text) == expected


def test_trunk_config_defaults_and_aliases(tmp_path):
    path = tmp_path / "custom.csv"
    path.write_text("mydial,inter,intra\n1201200,0.001,0.002\n", encoding="utf-8")
    cfg = {"default_init_duration": 6, "default_increment": 1,
           "header_aliases": {"prefix": ["mydial"]}}
    row = by_prefix(convert(path, cfg))["1201200"]
    assert row[0] == "1201200"
    assert row[4] == "0.002"
    assert row[6] == "6" and row[7] == "1"


# --- validator -------------------------------------------------------------

def make_template(rows):
    return pd.DataFrame(rows, columns=TEMPLATE_COLUMNS, dtype=str)


def good_row(prefix, inter="0.001", intra="0.001", ind="0.001", init="0", duration="12", inc="6",
             grace="", date="2099-11-01"):
    return [prefix, "NANPA", inter, intra, ind, init, duration, inc, grace, date]


def codes(issues):
    return {i.code for i in issues}


def test_validator_clean_deck_passes():
    df = make_template([good_row("1201200"), good_row("1201201", inter="0.002", intra="0.002", ind="0.002")])
    assert validate(df) == []
    assert not has_errors(validate(df))


def test_validator_duplicate_prefix():
    df = make_template([good_row("1201200"), good_row("1201200")])
    issues = validate(df)
    assert "duplicate_prefix" in codes(issues)
    assert has_errors(issues)


def test_validator_bad_and_empty_rate():
    assert "bad_rate" in codes(validate(make_template([good_row("1201200", inter="abc")])))
    assert "bad_rate" in codes(validate(make_template([good_row("1201200", inter="-0.1")])))
    assert "empty_rate" in codes(validate(make_template([good_row("1201200", inter="")])))


def test_validator_prefix_digits_error_and_length_warning():
    assert "bad_prefix" in codes(validate(make_template([good_row("12a0120")])))
    for odd in ("2201200", "1212"):        # non-NPANXX length -> warning, not a blocker
        issues = validate(make_template([good_row(odd)]))
        assert "prefix_length" in codes(issues)
        assert not has_errors(issues)


def test_validator_bad_int_field():
    assert "bad_int_field" in codes(validate(make_template([good_row("1201200", duration="0")])))
    assert "bad_int_field" in codes(validate(make_template([good_row("1201200", inc="x")])))


def test_validator_bad_effective_date():
    row = good_row("1201200")
    row[9] = "not-a-date"
    assert "bad_effective_date" in codes(validate(make_template([row])))


def test_validator_header_mismatch():
    df = make_template([good_row("1201200")]).drop(columns=["grace_time"])
    assert "header_mismatch" in codes(validate(df))


# --- convert CLI -----------------------------------------------------------

def test_missing_required_columns():
    from mapper import missing_required_columns

    assert missing_required_columns(["Foo", "Bar", "Baz"]) == ["prefix", "inter_rate", "intra_rate"]
    assert missing_required_columns(["Prefix", "Inter Rate", "Intra Rate"]) == []
    assert missing_required_columns(["Code", "Interstate", "Intrastate"]) == []


# --- prefix normalization ---------------------------------------------------

def test_bare_npanxx_prefix_gets_country_code(tmp_path):
    path = tmp_path / "bare.csv"
    path.write_text("Prefix,Inter Rate,Intra Rate\n201555,0.0005,0.0009\n", encoding="utf-8")

    row = by_prefix(convert(path))["1201555"]

    assert row[0] == "1201555"


def test_normalize_prefix_adds_country_code_to_every_numeric_prefix():
    series = pd.Series(["201555", "1201555", "44201234", "2015555", "abcd"])

    out = normalize_prefix(series).tolist()

    assert out == ["1201555", "1201555", "144201234", "12015555", "abcd"]


def test_prefix_parts_split_standard_and_malformed_prefixes():
    import prefixes

    standard = prefixes.split_prefix("1201200")
    assert standard["country_code"] == "1" and standard["npa"] == "201"
    assert standard["nxx"] == "200" and standard["valid"] is True

    long = prefixes.split_prefix("12079995")
    assert (long["country_code"], long["npa"], long["nxx"]) == ("1", "207", "9995")
    assert long["valid"] is False

    short = prefixes.split_prefix("1204")
    assert (short["country_code"], short["npa"], short["nxx"]) == ("1", "204", "")
    assert short["valid"] is False

    bare = prefixes.split_prefix("201555")
    assert bare["normalized"] == "1201555" and bare["valid"] is False


def test_explicit_none_defaults_fall_back():
    frame = pd.DataFrame({"Prefix": ["1201200"], "Inter Rate": ["0.001"], "Intra Rate": ["0.001"]})

    out = to_template(frame, {"default_init_duration": None, "default_increment": None})

    assert out.iloc[0]["init_duration"] == "12"      # not the string "None"
    assert out.iloc[0]["increment"] == "6"


# --- hardening: cleaner ----------------------------------------------------

def test_cleaner_normalises_excel_numeric_cells():
    from cleaner import _cell

    assert _cell(1201200.0) == "1201200"
    assert _cell("1201200.0") == "1201200"          # xlsx read as text
    assert _cell(0.0012) == "0.0012"
    assert _cell("1E-05") == "0.00001"
    assert _cell("1e9999999") == "1e9999999"        # never expand a hostile exponent
    assert _cell(None) == ""
    assert _cell(float("nan")) == ""


def test_a_hash_comment_with_header_words_is_not_a_header():
    from cleaner import _split_header_and_rows

    rows = [
        ["# International rates", " effective 2026-11-01"],
        ["# interstate rates", "effective 2026-11-01"],
        ["Prefix", "Inter Rate", "Intra Rate"],
        ["1201200", "0.001", "0.001"],
    ]

    header, data = _split_header_and_rows(rows)

    assert header == ["Prefix", "Inter Rate", "Intra Rate"]
    assert data == [["1201200", "0.001", "0.001"]]


def test_a_hash_header_is_still_detected():
    from cleaner import _split_header_and_rows

    rows = [
        ["# Code", "Interstate", "Intrastate", "Indeterminate",
         "Destination", "EffectiveDateUTC"],
        ["1201200", "0.001", "0.001", "0.001", "NANPA", "2026-11-01"],
    ]

    header, data = _split_header_and_rows(rows)

    assert header[0] == "Code"
    assert "EffectiveDateUTC" in header
    assert data[0][0] == "1201200"


def test_a_semicolon_delimited_csv_is_read(tmp_path):
    path = tmp_path / "semicolon.csv"
    path.write_text("Prefix;Inter Rate;Intra Rate\n1201200;0.001;0.001\n", encoding="utf-8")

    frame = read_clean(path)

    assert list(frame.columns) == ["Prefix", "Inter Rate", "Intra Rate"]
    assert frame.iloc[0]["Prefix"] == "1201200"


def test_a_tab_delimited_csv_is_read(tmp_path):
    path = tmp_path / "tab.csv"
    path.write_text("Prefix\tInter Rate\tIntra Rate\n1201200\t0.001\t0.001\n", encoding="utf-8")

    frame = read_clean(path)

    assert list(frame.columns) == ["Prefix", "Inter Rate", "Intra Rate"]
    assert frame.iloc[0]["Prefix"] == "1201200"


def test_a_zip_that_expands_too_large_is_refused(tmp_path, monkeypatch):
    import cleaner

    path = tmp_path / "huge.zip"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("rates.csv", "Prefix,Inter Rate,Intra Rate\n1201200,0.001,0.001\n")
    monkeypatch.setattr(cleaner, "MAX_ARCHIVE_BYTES", 10)

    with pytest.raises(ValueError, match="above the 10-byte limit"):
        read_clean(path)


def test_cleaner_rejects_rows_with_extra_fields():
    from cleaner import _split_header_and_rows

    with pytest.raises(ValueError, match="check the delimiter"):
        _split_header_and_rows([["Prefix", "Rate"], ["1201200", "0.001", "junk"]])


def test_cleaner_tolerates_trailing_empty_fields():
    from cleaner import _split_header_and_rows

    _, rows = _split_header_and_rows([["Prefix", "Rate"], ["1201200", "0.001", ""]])
    assert rows == [["1201200", "0.001"]]


def test_a_corrupt_zip_is_a_clear_value_error(tmp_path):
    path = tmp_path / "bad.zip"
    path.write_bytes(b"this is not a zip file")

    with pytest.raises(ValueError, match="not a valid zip file"):
        read_clean(path)


def test_a_corrupt_xlsx_is_a_clear_value_error(tmp_path):
    path = tmp_path / "bad.xlsx"
    path.write_bytes(b"this is not an excel file")

    with pytest.raises(ValueError, match="not a valid xlsx file"):
        read_clean(path)


def test_an_unreadable_file_is_a_clear_value_error(tmp_path):
    path = tmp_path / "rates.csv"
    path.mkdir()                                  # read_bytes() raises IsADirectoryError

    with pytest.raises(ValueError, match="cannot read file"):
        read_clean(path)


def test_cleaner_reads_utf16_csv(tmp_path):
    path = tmp_path / "deck.csv"
    path.write_bytes("Prefix,Inter Rate,Intra Rate\n1201200,0.001,0.001\n".encode("utf-16"))

    frame = read_clean(path)

    assert list(frame.columns) == ["Prefix", "Inter Rate", "Intra Rate"]
    assert frame.iloc[0]["Prefix"] == "1201200"


def _two_sheet_book(tmp_path):
    """A workbook with a cover sheet and a rates sheet - genuinely ambiguous."""
    path = tmp_path / "deck.xlsx"
    with pd.ExcelWriter(path) as writer:
        pd.DataFrame([["Notes"], ["see rates tab"]]).to_excel(
            writer, sheet_name="cover", header=False, index=False)
        pd.DataFrame([["Prefix", "Inter Rate", "Intra Rate"], ["1201200", "0.001", "0.001"]]).to_excel(
            writer, sheet_name="rates", header=False, index=False)
    return path


def test_cleaner_asks_which_sheet_when_there_are_several(tmp_path):
    """Two non-empty sheets is an ambiguity the file cannot settle; ask, never guess."""
    path = _two_sheet_book(tmp_path)
    asked = {}

    def pick(what, candidates):
        asked["what"] = what
        asked["candidates"] = candidates
        return "rates"

    frame = read_clean(path, pick=pick)

    assert asked["candidates"] == ["cover", "rates"]
    assert "sheet" in asked["what"]
    assert list(frame.columns) == ["Prefix", "Inter Rate", "Intra Rate"]
    assert len(frame) == 1


def test_cleaner_stops_on_several_sheets_without_a_chooser(tmp_path):
    """Headless: stop and show the human, per AGENTS.md section 2."""
    path = _two_sheet_book(tmp_path)

    with pytest.raises(UnknownLayout, match="cover"):
        read_clean(path)


def test_cleaner_uses_the_chosen_sheet_not_the_largest(tmp_path):
    """The human may deliberately pick the smaller sheet; their answer wins."""
    path = _two_sheet_book(tmp_path)

    frame = read_clean(path, pick=lambda _what, _c: "cover")

    assert list(frame.columns) != ["Prefix", "Inter Rate", "Intra Rate"]


def test_cleaner_rejects_a_chooser_answer_outside_the_candidates(tmp_path):
    path = _two_sheet_book(tmp_path)

    with pytest.raises(UnknownLayout, match="not one of"):
        read_clean(path, pick=lambda _what, _c: "nonsense")


def test_a_single_sheet_workbook_never_asks(tmp_path):
    """The common case must not gain a prompt: one sheet is not ambiguous."""
    path = tmp_path / "one.xlsx"
    with pd.ExcelWriter(path) as writer:
        pd.DataFrame([["Prefix", "Inter Rate"], ["1201200", "0.001"]]).to_excel(
            writer, sheet_name="only", header=False, index=False)
    asked = []

    frame = read_clean(path, pick=lambda what, cands: asked.append(what) or cands[0])

    assert asked == []
    assert list(frame.columns) == ["Prefix", "Inter Rate"]


# --- hardening: validator --------------------------------------------------

def test_validator_rejects_non_finite_rates():
    assert "bad_rate" in codes(validate(make_template([good_row("1201200", inter="Infinity")])))
    assert "bad_rate" in codes(validate(make_template([good_row("1201200", inter="NaN")])))


def test_validator_rejects_non_ascii_prefix():
    issues = validate(make_template([good_row("١٢٠١٢٠٠")]))
    assert "bad_prefix" in codes(issues) and has_errors(issues)


def test_validator_rejects_zero_row_deck():
    issues = validate(make_template([]))
    assert "empty_deck" in codes(issues) and has_errors(issues)


def test_validator_checks_connect_fee_and_grace_time():
    assert "bad_connect_fee" in codes(validate(make_template([good_row("1201200", init="free")])))
    assert "bad_grace_time" in codes(validate(make_template([good_row("1201200", grace="abc")])))
    assert validate(make_template([good_row("1201200", grace="0")])) == []


def test_rate_headers_with_rate_suffix():
    frame = pd.DataFrame({
        "1NPANXX": ["1201200"],
        "Interstate Rate": ["0.00162"],
        "Intrastate Rate": ["0.00162"],
        "Effective Date": ["11/12/26"],
    })

    out = to_template(frame)

    assert out.iloc[0]["inter_rate"] == "0.00162"
    assert out.iloc[0]["intra_rate"] == "0.00162"
    assert out.iloc[0]["indeterminate_rate"] == "0.00162"
    assert out.iloc[0]["effective_date"] == "2026-11-12"


# --- ambiguous zips --------------------------------------------------------

def _zip_with(tmp_path, members):
    """A zip holding each ``name -> text`` pair."""
    archive = tmp_path / "deck.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        for name, text in members.items():
            zf.writestr(name, text)
    return archive


def _rates_csv(prefix="1201200"):
    return f"Prefix,Inter Rate,Intra Rate\n{prefix},0.001,0.001\n"


def test_a_two_file_zip_asks_which_one(tmp_path):
    """Two CSVs in a zip is an ambiguity; guessing the first could upload the wrong deck."""
    archive = _zip_with(tmp_path, {"a.csv": _rates_csv("1201200"),
                                   "b.csv": _rates_csv("1301300")})
    asked = {}

    def pick(what, candidates):
        asked["candidates"] = list(candidates)
        return "b.csv"

    frame = read_clean(archive, pick=pick)

    assert asked["candidates"] == ["a.csv", "b.csv"]
    assert frame.iloc[0]["Prefix"] == "1301300"     # the chosen file, not the first


def test_a_two_file_zip_stops_without_a_chooser(tmp_path):
    """Headless must stop and name the candidates, never pick one silently."""
    archive = _zip_with(tmp_path, {"a.csv": _rates_csv(), "b.csv": _rates_csv()})

    with pytest.raises(UnknownLayout, match="a.csv"):
        read_clean(archive)


def test_a_single_file_zip_never_asks(tmp_path):
    archive = _zip_with(tmp_path, {"only.csv": _rates_csv()})
    asked = []

    frame = read_clean(archive, pick=lambda what, cands: asked.append(what) or cands[0])

    assert asked == []
    assert frame.iloc[0]["Prefix"] == "1201200"


def test_a_zip_chooser_answer_outside_the_members_raises(tmp_path):
    archive = _zip_with(tmp_path, {"a.csv": _rates_csv(), "b.csv": _rates_csv()})

    with pytest.raises(UnknownLayout, match="not one of"):
        read_clean(archive, pick=lambda _what, _c: "c.csv")


def test_macos_metadata_is_not_counted_as_a_candidate(tmp_path):
    """The __MACOSX entries must not make a one-deck zip look ambiguous."""
    archive = _zip_with(tmp_path, {
        "only.csv": _rates_csv(),
        "__MACOSX/._only.csv": "junk",
    })
    asked = []

    read_clean(archive, pick=lambda what, cands: asked.append(cands) or cands[0])

    assert asked == []
