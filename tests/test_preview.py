"""Streamed CSV preview paging (DASHBOARD_PLAN test 9 speed budget)."""
import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import preview


def _write(path, header, rows):
    lines = [",".join(header)]
    lines.extend(",".join(map(str, row)) for row in rows)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_default_and_parsed_page_sizes_are_bounded():
    assert preview.DEFAULT_PAGE_SIZE == 30
    assert preview.MAX_PAGE_SIZE == 100
    assert preview.PAGE_SIZE_OPTIONS == (30, 50, 100)
    assert preview.parse_page_size(None) == 30
    assert preview.parse_page_size("abc") == 30
    assert preview.parse_page_size("0") == 30
    assert preview.parse_page_size("30") == 30
    assert preview.parse_page_size("31") == 50
    assert preview.parse_page_size("75") == 100
    assert preview.parse_page_size("500") == 100


def test_read_page_slices_rows_and_reports_paging(tmp_path):
    rows = [(f"120{i:04d}", "0.001", "0.001") for i in range(250)]
    path = _write(tmp_path / "deck.csv", ("prefix", "inter_rate", "intra_rate"), rows)

    first = preview.read_page(path, page=1, page_size=100)
    third = preview.read_page(path, page=3, page_size=100)

    assert first["columns"] == ["prefix", "inter_rate", "intra_rate"]
    assert first["total"] == 250 and first["pages"] == 3
    assert len(first["rows"]) == 100
    assert first["rows"][0][0] == "1200000"
    assert third["start"] == 200 and len(third["rows"]) == 50
    assert third["rows"][0][0] == "1200200"


def test_default_page_has_30_rows(tmp_path):
    path = _write(tmp_path / "thirty.csv", ("prefix",),
                  [(f"120{i:04d}",) for i in range(45)])

    first = preview.read_page(path)
    second = preview.read_page(path, page=2)

    assert first["page_size"] == 30 and len(first["rows"]) == 30
    assert first["pages"] == 2 and first["total"] == 45
    assert len(second["rows"]) == 15 and second["start"] == 30


def test_header_only_file_has_no_rows(tmp_path):
    path = _write(tmp_path / "empty.csv", ("prefix", "inter_rate"), [])

    page = preview.read_page(path)

    assert page["total"] == 0 and page["rows"] == [] and page["pages"] == 1


def test_page_beyond_the_end_is_empty(tmp_path):
    path = _write(tmp_path / "small.csv", ("prefix",), [("1201200",)])

    page = preview.read_page(path, page=5, page_size=100)

    assert page["rows"] == []
    assert page["total"] == 1


def test_total_hint_avoids_counting_past_the_page(tmp_path):
    path = _write(tmp_path / "small.csv", ("prefix",), [("1201200",), ("1201201",)])

    page = preview.read_page(path, page=1, page_size=1, total_hint=2)

    assert page["total"] == 2 and page["pages"] == 2 and len(page["rows"]) == 1


def test_100k_row_preview_page_is_fast(tmp_path):
    path = tmp_path / "big.csv"
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("prefix,inter_rate,intra_rate\n")
        for i in range(100_000):
            handle.write(f"120{i:04d},0.001,0.001\n")

    start = time.perf_counter()
    page = preview.read_page(path, page=500, page_size=100, total_hint=100_000)
    elapsed = time.perf_counter() - start

    assert page["total"] == 100_000
    assert page["start"] == 49_900
    assert len(page["rows"]) == 100
    assert elapsed < 0.3


def test_read_selected_rows_streams_only_requested_indexes(tmp_path):
    path = _write(tmp_path / "selected.csv", ("prefix", "inter_rate"),
                  [(f"120{i:04d}", "0.001") for i in range(10)])

    data = preview.read_selected_rows(path, [7, 2, 9, 999])

    assert data["columns"] == ["prefix", "inter_rate"]
    assert [index for index, _row in data["rows"]] == [2, 7, 9]
    assert data["rows"][0][1][0] == "1200002"
    assert preview.read_selected_rows(path, [], limit=10) == {"columns": [], "rows": []}


def test_read_page_filters_npa_nxx_and_full_prefix(tmp_path):
    path = _write(tmp_path / "parts.csv", ("prefix", "inter_rate"),
                  [("1201200", "1"), ("1201299", "2"), ("1301200", "3")])

    assert preview.read_page(path, npa="201")["total"] == 2
    nxx = preview.read_page(path, nxx="299")
    assert nxx["total"] == 1 and nxx["rows"][0][0] == "1201299"
    full = preview.read_page(path, q="1301200")
    assert full["total"] == 1 and full["rows"][0][0] == "1301200"
