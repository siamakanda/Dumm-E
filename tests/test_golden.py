"""Golden dataset: each real carrier file converts byte-for-byte to its expected output."""
import json
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

from cleaner import read_clean
from mapper import TEMPLATE_COLUMNS, to_template

ROOT = pathlib.Path(__file__).parent.parent
GOLDEN = pathlib.Path(__file__).parent / "golden"


def profiles():
    return sorted(GOLDEN.glob("*/profile.json"))


def convert(profile):
    source = ROOT / profile["input"]
    frame = to_template(read_clean(source), {
        "default_init_duration": profile["init_duration"],
        "default_increment": profile["increment"],
    })
    frame["effective_date"] = profile["effective_date"]
    return frame.to_csv(index=False, encoding="utf-8", columns=TEMPLATE_COLUMNS)


@pytest.mark.parametrize("profile_path", profiles(), ids=lambda p: p.parent.name)
def test_golden_output_is_byte_for_byte(profile_path):
    profile = json.loads(profile_path.read_text(encoding="utf-8"))

    got = convert(profile).encode("utf-8")
    expected = (profile_path.parent / "expected.csv").read_bytes()

    assert got == expected


def test_blc_verified_rows_still_hold():
    """The three rows pinned in AGENTS.md section 4 must survive any converter change."""
    rows = (GOLDEN / "BLC_Platinum_Plus_Q3_2026_11_02" / "expected.csv").read_text(
        encoding="utf-8").splitlines()[1:]
    by_prefix = {row.split(",")[0]: row for row in rows}

    assert by_prefix["1201200"].startswith("1201200,NANPA,0.0012,0.0012,0.0012,")
    assert by_prefix["1201201"].startswith("1201201,NANPA,0.00234,0.00234,0.00234,")
    assert by_prefix["1201202"].startswith("1201202,NANPA,0.0012,0.0012,0.0012,")


def test_convo_and_dial_world_agree_on_shared_prefixes():
    convo = to_template(read_clean(ROOT / "tests/fixtures/"
                                   "RATES-CONVO_2020_NPANXX_12_6-2026-11-01.csv"))
    dial = to_template(read_clean(ROOT / "tests/fixtures/"
                                  "DIAL WORLD  Prefix_6060 11_01_2026.csv"))
    convo_rates = {(r.prefix, r.inter_rate, r.intra_rate) for r in convo.itertuples()}
    dial_rates = {(r.prefix, r.inter_rate, r.intra_rate) for r in dial.itertuples()}

    assert convo_rates & dial_rates          # the two layouts describe the same rates
