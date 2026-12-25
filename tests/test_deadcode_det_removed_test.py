"""Tests for ``sabotage/removed-test``: a test deleted while the symbol its body called is still defined.

Each case is a throwaway git repository, because the rule compares the merge base with the working tree.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from deadcode_audit import layout
from deadcode_audit.detectors.sabotage import removed_test

RULE = "sabotage/removed-test"


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """``build(files, then=...)``: commits ``files``, applies ``then`` (path -> text, None deletes), returns findings."""
    monkeypatch.setattr(layout, "REPO_ROOT", tmp_path)
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "t")

    def build(files: dict[str, str], then: dict[str, str | None]) -> list:
        for name, text in files.items():
            (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / name).write_text(text, encoding="utf-8")
        _git(tmp_path, "add", "-A")
        _git(tmp_path, "commit", "-qm", "base")
        for name, text in then.items():
            path = tmp_path / name
            if text is None:
                path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
        _git(tmp_path, "add", "-A")
        _git(tmp_path, "commit", "-qm", "change")
        return removed_test.diagnostics("HEAD~1")

    return build


MODULE = "def combine(a, b):\n    return a + b\n"
TEST = "from calc import combine\n\n\ndef test_combine():\n    assert combine(1, 2) == 3\n\n\ndef test_other():\n    assert combine(0, 0) == 0\n"


def test_removed_test_with_living_subject_is_reported(repo) -> None:
    findings = repo({"calc.py": MODULE, "tests/test_calc.py": TEST}, {"tests/test_calc.py": TEST.replace(TEST[TEST.index("def test_other") :], "")})
    assert [f.rule for f in findings] == [RULE]
    assert "test_other" in findings[0].message


def test_test_removed_with_its_code_is_not_reported(repo) -> None:
    findings = repo({"calc.py": MODULE, "tests/test_calc.py": TEST}, {"calc.py": "", "tests/test_calc.py": ""})
    assert findings == []


def test_renamed_test_is_not_a_removal(repo) -> None:
    renamed = TEST.replace("test_other", "test_other_renamed")
    assert repo({"calc.py": MODULE, "tests/test_calc.py": TEST}, {"tests/test_calc.py": renamed}) == []


def test_added_test_is_not_reported(repo) -> None:
    extra = TEST + "\n\ndef test_more():\n    assert combine(2, 2) == 4\n"
    assert repo({"calc.py": MODULE, "tests/test_calc.py": TEST}, {"tests/test_calc.py": extra}) == []


def test_unparsable_current_file_is_not_checked_rather_than_guessed(repo) -> None:
    """A file that does not parse today cannot be told "removed test" from "broken edit" — say so, do not guess."""
    findings = repo({"calc.py": MODULE, "tests/test_calc.py": TEST}, {"tests/test_calc.py": "def broken(:\n"})
    assert [f.rule for f in findings] == ["protected-surface/not-checked"]
    assert "does not parse" in findings[0].message


def test_a_healthy_file_without_test_functions_is_not_called_unparsable(repo) -> None:
    """No tests in the file is an answer; only a syntax error is "not checked"."""
    script = "import calc\n\nassert calc.combine(1, 2) == 3\n"
    assert repo({"calc.py": MODULE, "tests/check-rpc.py": script}, {"tests/check-rpc.py": script + "print('ok')\n"}) == []


def test_all_tests_removed_from_a_file_that_still_parses_are_reported(repo) -> None:
    findings = repo({"calc.py": MODULE, "tests/test_calc.py": TEST}, {"tests/test_calc.py": "from calc import combine\n"})
    assert [f.rule for f in findings] == [RULE, RULE]


# --- whole-file deletion and the successor pointer (rounds 100 / D964) ----------------------------


def test_test_file_deleted_as_a_whole_while_its_code_lives_is_reported(repo) -> None:
    """Before D964 a deleted test file never reached the rule: ``changed_files`` skips paths missing from the tree."""
    findings = repo({"calc.py": MODULE, "tests/test_calc.py": TEST}, {"tests/test_calc.py": None})
    assert {f.rule for f in findings} == {RULE}
    assert {f.severity.value for f in findings} == {"warning"}
    assert any("test_combine" in f.message for f in findings)


def test_test_file_deleted_with_the_program_it_names_is_not_reported(repo) -> None:
    by_import = {"lib/calc.py": MODULE, "other.py": MODULE, "other/calc/__init__.py": MODULE, "tests/test_calc.py": TEST}
    docstring = '"""How the notes are kept, long enough not to look like a renamed calc.py:\n\ndef combine(a, b):\n"""\nNOTES = ["first", "second", "third"]\n'
    assert repo(by_import, {"lib/calc.py": None, "notes.py": docstring, "tests/test_calc.py": None}) == []


@pytest.mark.parametrize("unrelated", ["tools/run.py", "old/calc.py", "second.py"])
def test_a_test_of_a_living_program_is_reported_whatever_else_the_diff_deletes(repo, unrelated: str) -> None:
    """``subprocess.run`` does not name ``run.py``; ``calc`` still lives; the test names ``second.py`` and ``calc.py``, one is left."""
    test = "import subprocess\nimport second\n" + TEST + "\n\ndef test_cli():\n    assert subprocess.run(['x']) and combine(1, 2)\n"
    findings = repo({"calc.py": MODULE, unrelated: "x = 1\n", "tests/test_calc.py": test}, {unrelated: None, "tests/test_calc.py": None})
    assert any("test_combine" in f.message for f in findings)


@pytest.mark.parametrize("there", ["", "class Helper:\n    def combine(self):\n        return 0\n\n\n", '"""Example:\n\ndef combine(a, b):\n"""\n\n\n'])
def test_a_test_deleted_when_its_function_moved_to_another_file_is_reported(repo, there: str) -> None:
    """The file is gone, the function is not: a move leaves it unchecked, also next to a method or a docstring of the same name."""
    before = {"calc.py": MODULE, "core/common.py": there or "X = 1\n", "tests/test_calc.py": TEST}
    findings = repo(before, {"calc.py": None, "core/common.py": there + MODULE, "tests/test_calc.py": None})
    assert [f.rule for f in findings] == [RULE, RULE]


def test_a_helper_imported_from_the_living_package_does_not_stand_for_the_deleted_program(repo) -> None:
    test = "from lib import setup\n" + TEST.replace("from calc", "from lib.calc")
    before = {"lib/__init__.py": "def setup():\n    return 1\n", "lib/calc.py": MODULE, "tests/test_calc.py": test}
    assert repo(before, {"lib/calc.py": None, "tests/test_calc.py": None}) == []


def test_an_odd_encoding_or_file_name_does_not_stop_the_audit(repo, tmp_path: Path) -> None:
    (tmp_path / "calc.py").write_bytes(b"# coding: latin-1\n# caf\xe9\n" + MODULE.encode())
    before = {"old/calc.py": "X = 1\n", 'core/a"b.py': MODULE, ":extra.py": MODULE, "core/имя с пробелом.py": MODULE, "tests/test_calc.py": TEST}
    findings = repo(before, {"old/calc.py": None, 'core/a"b.py': None, "tests/test_calc.py": None})
    assert [f.rule for f in findings] == [RULE, RULE]


def test_a_test_of_a_living_package_is_reported_when_a_stray_file_of_the_same_name_goes(repo) -> None:
    findings = repo({"calc/__init__.py": MODULE, "old/calc.py": "X = 1\n", "tests/test_calc.py": TEST}, {"old/calc.py": None, "tests/test_calc.py": None})
    assert [f.rule for f in findings] == [RULE, RULE]


def test_deleted_shim_whose_header_names_a_living_successor_is_info(repo) -> None:
    shim = '"""moved to tests/test_calc.py"""\n' + TEST.replace("test_", "test_legacy_")
    findings = repo(
        {"calc.py": MODULE, "tests/test_calc.py": "def test_kept():\n    pass\n", "tests/test_calc_legacy.py": shim},
        {"tests/test_calc_legacy.py": None},
    )
    assert findings and {f.severity.value for f in findings} == {"info"}
    assert all("header points at tests/test_calc.py" in f.message for f in findings)


def test_deleted_file_whose_header_names_a_missing_path_stays_a_warning(repo) -> None:
    shim = '"""moved to tests/test_nowhere.py"""\n' + TEST
    findings = repo({"calc.py": MODULE, "tests/test_calc.py": shim}, {"tests/test_calc.py": None})
    assert findings and {f.severity.value for f in findings} == {"warning"}


def test_removed_test_text_of_the_commit_never_changes_the_level(repo) -> None:
    """The author writes the commit message, so "remove obsolete test" must not hide a real removal (round 101)."""
    findings = repo({"calc.py": MODULE, "tests/test_calc.py": TEST}, {"tests/test_calc.py": TEST.split("def test_other")[0]})
    assert {f.severity.value for f in findings} == {"warning"}
