"""Tests for ``sabotage/removed-test``: a test deleted while the symbol its body called is still defined.

Each case is a throwaway git repository, because the rule compares the merge base with the working tree.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from deadcode_audit import layout
from deadcode_audit.detectors import removed_test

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
