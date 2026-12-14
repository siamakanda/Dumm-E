"""Rate diff against the trunk's active deck (pure, offline)."""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import config
from diff import compare_files, delta_warning

HEADER = "prefix,inter_rate,intra_rate,indeterminate_rate\n"


def converted(tmp_path, *rows, name="new.converted.csv"):
    path = tmp_path / name
    body = "".join(",".join(map(str, row)) + "\n" for row in rows)
    path.write_text(HEADER + body, encoding="utf-8")
    return path


def active(prefix, inter="0.010", intra="0.010", ind="0.010"):
    return {"prefix": prefix, "inter_rate": inter, "intra_rate": intra,
            "indeterminate_rate": ind}


def test_counts_new_removed_and_changed(tmp_path):
    path = converted(tmp_path,
                     ("1201200", "0.015", "0.015", "0.015"),   # shared, moved
                     ("1209999", "0.020", "0.020", "0.020"))   # brand new
    rows = [active("1201200"), active("1201111")]             # 1201111 was removed

    diff = compare_files([path], rows, deck_id=203)

    assert diff.active_deck_id == 203
    assert diff.new_prefixes == 1
    assert diff.removed_prefixes == 1
    assert diff.changed_prefixes == 1
    assert diff.increased == 3                                # all three rate columns went up
    assert diff.decreased == 0


def test_decimal_equality_ignores_trailing_zero(tmp_path):
    """0.0070 and 0.007 are the same rate; a float compare could read them as different."""
    path = converted(tmp_path, ("1201200", "0.007", "0.007", "0.007"))
    rows = [active("1201200", "0.0070", "0.0070", "0.0070")]

    diff = compare_files([path], rows, deck_id=203)

    assert diff.changed_prefixes == 0
    assert diff.increased == 0 and diff.decreased == 0
    assert diff.largest_moves == []


def test_largest_moves_are_ordered_by_size(tmp_path):
    path = converted(tmp_path,
                     ("1201200", "0.005", "0.010", "0.010"),   # +0.004 on inter
                     ("1201201", "0.002", "0.010", "0.010"))   # +0.001 on inter
    rows = [active("1201200", "0.001", "0.010", "0.010"),
            active("1201201", "0.001", "0.010", "0.010")]

    diff = compare_files([path], rows, deck_id=203)

    assert diff.largest_moves[0][:2] == ("1201200", "inter_rate")
    assert diff.largest_moves[0][3] == "0.005"                # new text echoed
    assert diff.largest_moves[0][4] == "0.004"                # Decimal delta, no float noise


def test_multiple_files_are_unioned(tmp_path):
    first = converted(tmp_path, ("1201200", "0.010", "0.010", "0.010"), name="a.csv")
    second = converted(tmp_path, ("1201201", "0.010", "0.010", "0.010"), name="b.csv")
    rows = [active("1201200"), active("1201201")]

    diff = compare_files([first, second], rows, deck_id=203)

    assert diff.new_prefixes == 0
    assert diff.removed_prefixes == 0


def test_delta_warning_when_the_new_deck_is_too_small(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "PREFIX_COUNT_FULL_WARN", 0.70)
    path = converted(tmp_path, *[("12012%02d" % i, "0.01", "0.01", "0.01") for i in range(5)])
    rows = [active("12012%02d" % i) for i in range(10)]        # new covers 50%

    diff = compare_files([path], rows, deck_id=203)
    warning = delta_warning(diff)

    assert diff.prefix_ratio == 0.5
    assert warning is not None and warning.code == "delta_as_full"
    assert warning.level == "warn"


def test_no_delta_warning_for_a_full_replacement(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "PREFIX_COUNT_FULL_WARN", 0.70)
    path = converted(tmp_path, *[("12012%02d" % i, "0.01", "0.01", "0.01") for i in range(8)])
    rows = [active("12012%02d" % i) for i in range(10)]        # new covers 80%

    diff = compare_files([path], rows, deck_id=203)

    assert diff.prefix_ratio == 0.8
    assert delta_warning(diff) is None


def test_no_active_deck_is_not_comparable(tmp_path):
    path = converted(tmp_path, ("1201200", "0.01", "0.01", "0.01"))

    diff = compare_files([path], [], deck_id=None)

    assert diff.comparable is False
    assert delta_warning(diff) is None
