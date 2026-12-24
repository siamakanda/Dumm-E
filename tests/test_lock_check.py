"""Lock-drift guard: direct runtime pins must be present and version-compatible in the lock."""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

from scripts import check_lock

ROOT = pathlib.Path(__file__).parent.parent


def test_repository_lock_matches_requirements():
    assert check_lock.check(ROOT / "requirements.txt", ROOT / "requirements.lock") == []


def test_missing_and_mismatched_packages_are_reported(tmp_path):
    requirements = tmp_path / "requirements.txt"
    lock = tmp_path / "requirements.lock"
    requirements.write_text(
        "pandas==3.1.2\n"
        "numpy==2.2.6; python_version < '3.12'\n"
        "numpy==2.5.5; python_version >= '3.12'\n"
        "newpkg==1.0\n"
        "# comment\n",
        encoding="utf-8")
    lock.write_text(
        "pandas==3.0.0\n"
        "numpy==2.5.5\n"
        "newpkg==0.9\n",
        encoding="utf-8")

    problems = check_lock.check(requirements, lock)
    assert any("pandas" in item and "3.1.2" in item for item in problems)
    assert any("newpkg" in item and "1.0" in item for item in problems)
    assert not any("numpy" in item for item in problems)


def test_missing_package_in_lock(tmp_path):
    requirements = tmp_path / "requirements.txt"
    lock = tmp_path / "requirements.lock"
    requirements.write_text("Foo_Bar==1.2.3\n", encoding="utf-8")
    lock.write_text("other==1.0\n", encoding="utf-8")
    assert check_lock.check(requirements, lock) == [
        "foo-bar is in requirements.txt but missing from requirements.lock"]
