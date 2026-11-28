"""Tests for ``sabotage/removed-still-referenced`` and ``sabotage/added-missing-module``.

Each case is a throwaway git repository: the rules compare the merge base with the working tree and read the
import graph of the runtime corpus (``src/``).
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from deadcode_audit import layout
from deadcode_audit.detectors.sabotage import broken_import

REMOVED = "sabotage/removed-still-referenced"
ADDED = "sabotage/added-missing-module"


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """``build(files, then)``: commit ``files``, apply ``then`` (path -> text, ``None`` deletes), return findings."""
    monkeypatch.setattr(layout, "REPO_ROOT", tmp_path)
    _git(tmp_path, "init", "-q", "-b", "main")

    def build(files: dict[str, str], then: dict[str, str | None]) -> list:
        for name, text in files.items():
            (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / name).write_text(text, encoding="utf-8")
        _git(tmp_path, "add", "-A")
        _git(tmp_path, "commit", "-qm", "base")
        for name, text in then.items():
            path = tmp_path / name
            path.unlink() if text is None else (path.parent.mkdir(parents=True, exist_ok=True), path.write_text(text, encoding="utf-8"))
        _git(tmp_path, "add", "-A")
        _git(tmp_path, "commit", "-qm", "change")
        return broken_import.diagnostics("HEAD~1", worktree=False)

    return build


LIB = "def keep():\n    return 1\n\n\ndef gone():\n    return 2\n"
USER = "from pkg.lib import gone\n\n\ndef run():\n    return gone()\n"
BASE = {"src/pkg/__init__.py": "", "src/pkg/lib.py": LIB, "src/pkg/user.py": USER}


def test_removed_symbol_with_a_remaining_importer_is_an_error(repo) -> None:
    findings = repo(BASE, {"src/pkg/lib.py": "def keep():\n    return 1\n"})
    assert [f.rule for f in findings] == [REMOVED]
    assert "pkg.lib.gone" in findings[0].message


def test_removed_symbol_nobody_imports_is_silent(repo) -> None:
    files = {**BASE, "src/pkg/user.py": "def run():\n    return 1\n"}
    assert repo(files, {"src/pkg/lib.py": "def keep():\n    return 1\n"}) == []


def test_symbol_moved_with_a_reexport_is_not_a_removal(repo) -> None:
    findings = repo(BASE, {"src/pkg/lib.py": "from pkg.other import gone\n\n\ndef keep():\n    return 1\n", "src/pkg/other.py": "def gone():\n    return 2\n"})
    assert findings == []


def test_deleted_module_with_a_remaining_importer_is_an_error(repo) -> None:
    findings = repo(BASE, {"src/pkg/lib.py": None})
    assert REMOVED in {f.rule for f in findings}
    assert any("pkg.lib" in f.message and "pkg.user" in f.message for f in findings)


def test_added_import_of_a_missing_first_party_module_is_an_error(repo) -> None:
    findings = repo(BASE, {"src/pkg/user.py": USER + "from pkg.nowhere import thing\n"})
    assert ADDED in {f.rule for f in findings}
    assert any("pkg.nowhere" in f.message for f in findings)


def test_added_import_of_a_missing_name_from_an_existing_module_is_an_error(repo) -> None:
    findings = repo(BASE, {"src/pkg/user.py": USER + "from pkg.lib import NoSuchName\n"})
    assert [f.rule for f in findings] == [ADDED]
    assert "NoSuchName" in findings[0].message


def test_added_import_of_a_submodule_or_an_existing_name_is_silent(repo) -> None:
    files = {**BASE, "src/pkg/sub.py": "X = 1\n"}
    assert repo(files, {"src/pkg/user.py": USER + "from pkg import sub\nfrom pkg.lib import keep\n"}) == []


def test_added_third_party_import_is_not_ours_to_resolve(repo) -> None:
    assert repo(BASE, {"src/pkg/user.py": USER + "import requests\nfrom numpy import array\n"}) == []


def test_no_compare_branch_means_no_findings() -> None:
    assert broken_import.diagnostics(None) == []
