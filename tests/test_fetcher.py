import pathlib
import sys
import zipfile

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import fetcher
from mailbox import Attachment, parse_email

EMAILS = pathlib.Path(__file__).parent / "fixtures" / "emails"


class FakeResponse:
    def __init__(self, content, headers=None):
        self.content = content
        self.headers = headers or {}
        self.text = content.decode("utf-8", "replace")
        self.closed = False

    def raise_for_status(self):
        return None

    def iter_content(self, chunk_size=65536):
        for start in range(0, len(self.content), chunk_size):
            yield self.content[start:start + chunk_size]

    def close(self):
        self.closed = True


def load(name):
    return parse_email((EMAILS / name).read_bytes())


def test_save_attachment_sanitizes_name(tmp_path):
    attachment = Attachment("../../evil name.csv", "text/csv", b"a,b\n1,2\n")
    path = fetcher.save_attachment(attachment, tmp_path)
    assert path.name == "evil name.csv"
    assert path.read_bytes().startswith(b"a,b")


def test_extract_zip(tmp_path):
    archive = tmp_path / "deck.csv.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("inner/deck.csv", "a,b\n")
    out = fetcher.extract_zip(archive, tmp_path / "out")
    assert [p.name for p in out] == ["deck.csv"]
    assert out[0].read_text() == "a,b\n"


def test_download_url_writes_file(tmp_path, monkeypatch):
    response = FakeResponse(b"prefix,destination\n1201200,NANPA\n",
                            headers={"Content-Disposition": 'attachment; filename="rates.csv"'})
    monkeypatch.setattr(fetcher.requests, "get", lambda url, **kw: response)
    path = fetcher.download_url("https://x.example/rates.csv", tmp_path)
    assert path.name == "rates.csv"
    assert path.read_bytes().startswith(b"prefix")


def test_download_url_raises_when_blocked(tmp_path, monkeypatch):
    import pytest

    def boom(url, **kwargs):
        raise RuntimeError("blocked")

    monkeypatch.setattr(fetcher.requests, "get", boom)
    with pytest.raises(RuntimeError):
        fetcher.download_url("https://x.example/page", tmp_path, use_browser=True)


def test_fetch_deck_files_unzips_nuso(tmp_path):
    files = fetcher.fetch_deck_files(load("nuso.eml"), tmp_path)
    assert len(files) == 1
    assert files[0].suffix == ".csv"
    assert files[0].read_text(encoding="utf-8-sig").startswith("1NPANXX")


def test_extract_zip_keeps_same_named_members_apart(tmp_path):
    archive = tmp_path / "two.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("a/deck.csv", "one\n")
        zf.writestr("b/deck.csv", "two\n")

    out = fetcher.extract_zip(archive, tmp_path / "out")

    assert sorted(p.name for p in out) == ["deck.csv", "deck_2.csv"]
    assert sorted(p.read_text() for p in out) == ["one\n", "two\n"]


def test_extract_zip_isolates_a_corrupt_archive(tmp_path):
    archive = tmp_path / "broken.zip"
    archive.write_bytes(b"PK\x03\x04 definitely not a zip")

    assert fetcher.extract_zip(archive, tmp_path / "out") == []


def test_extract_zip_recurses_one_level(tmp_path):
    inner = tmp_path / "inner.zip"
    with zipfile.ZipFile(inner, "w") as zf:
        zf.writestr("deck.csv", "a,b\n")
    archive = tmp_path / "outer.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.write(inner, "nested/inner.zip")

    out = fetcher.extract_zip(archive, tmp_path / "out")

    assert [p.name for p in out] == ["deck.csv"]


def test_extract_zip_rejects_a_bomb(tmp_path, monkeypatch):
    monkeypatch.setattr(fetcher.config, "MAX_UNCOMPRESSED_BYTES", 10)
    archive = tmp_path / "big.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("deck.csv", "x" * 5000)

    assert fetcher.extract_zip(archive, tmp_path / "out") == []


def test_download_url_caps_the_size(tmp_path, monkeypatch):
    import pytest

    monkeypatch.setattr(fetcher.config, "MAX_DOWNLOAD_BYTES", 8)
    response = FakeResponse(b"0123456789")
    monkeypatch.setattr(fetcher.requests, "get", lambda url, **kw: response)

    with pytest.raises(ValueError, match="larger than"):
        fetcher.download_url("https://x.example/big.csv", tmp_path)


def test_download_url_rejects_an_html_content_type(tmp_path, monkeypatch):
    import pytest

    response = FakeResponse(b"<html>login</html>", headers={"Content-Type": "text/html; charset=utf-8"})
    monkeypatch.setattr(fetcher.requests, "get", lambda url, **kw: response)

    with pytest.raises(ValueError, match="not a file"):
        fetcher.download_url("https://x.example/deck.csv", tmp_path)
