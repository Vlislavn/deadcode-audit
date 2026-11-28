"""Diff-mode scan reports what the base did not have: a symbol the diff left without callers shows up in an untouched file.

Each case builds a throwaway git repo (base commit on ``main``, work on ``feature``) and scans it the way ``scan --changed`` does.
"""

import subprocess
from pathlib import Path

import pytest

from deadcode_audit import config, layout, scan
from deadcode_audit.detectors import ALL_DETECTORS

DEAD = "reachability/dead-symbol"
FOO = "def foo(x):\n    return x + 1\n\n\ndef only_tested():\n    return 1\n"
MAIN_CALLS = "from pkg.foo import foo\n\n\ndef run():\n    return foo(1)\n\n\nif __name__ == '__main__':\n    run()\n"
MAIN_NO_CALL = "def run():\n    return 2\n\n\nif __name__ == '__main__':\n    run()\n"
TEST_RUN = "from pkg.main import run\n\n\ndef test_run():\n    assert run() == 2\n"
TEST = TEST_RUN + "\n\ndef test_only_tested():\n    from pkg.foo import only_tested\n    assert only_tested() == 1\n"


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
        cwd=root, check=True, capture_output=True,
    )


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """``repo(work, worktree=False) -> [(file, message)]`` of the dead-symbol findings of a diff scan after ``work(root)``."""
    monkeypatch.setattr(layout, "REPO_ROOT", tmp_path)
    for name, text in {"src/pkg/__init__.py": "", "src/pkg/foo.py": FOO, "src/pkg/main.py": MAIN_CALLS, "tests/test_main.py": TEST}.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text, encoding="utf-8")
    _git(tmp_path, "init", "-b", "main")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-m", "base")
    _git(tmp_path, "checkout", "-b", "feature")

    def run(work, *, worktree: bool = False) -> list[tuple[str, str]]:
        work(tmp_path)
        if not worktree:
            _git(tmp_path, "add", "-A")
            _git(tmp_path, "commit", "-m", "work")
        result = scan.run_source_scan([], ALL_DETECTORS, config.load_deadcode_config(tmp_path), "main", worktree)
        return [(d.file_path, d.message.split(":")[0]) for d in result.diagnostics if d.rule == DEAD]

    return run


def _write(name: str, text: str):
    def work(root: Path) -> None:
        (root / name).write_text(text, encoding="utf-8")
    return work


def _all(*steps):
    def work(root: Path) -> None:
        for step in steps:
            step(root)
    return work


@pytest.mark.parametrize("worktree", [False, True])
def test_removing_the_only_call_flags_the_untouched_definition(repo, worktree: bool) -> None:
    assert repo(_write("src/pkg/main.py", MAIN_NO_CALL), worktree=worktree) == [("src/pkg/foo.py", "foo")]


def test_removed_call_and_new_unused_symbol_are_both_reported_once(repo) -> None:
    work = _all(_write("src/pkg/main.py", MAIN_NO_CALL), _write("src/pkg/extra.py", "def unused_helper(a):\n    return a * 2\n"))
    assert sorted(repo(work)) == [("src/pkg/extra.py", "unused_helper"), ("src/pkg/foo.py", "foo")]


def test_removing_the_test_that_used_a_symbol_changes_its_finding(repo) -> None:
    assert repo(_all(_write("src/pkg/main.py", MAIN_NO_CALL), _write("tests/test_main.py", TEST_RUN))) == [
        ("src/pkg/foo.py", "foo"), ("src/pkg/foo.py", "only_tested"),
    ]


@pytest.mark.parametrize("worktree", [False, True])
def test_ordinary_edits_report_nothing(repo, worktree: bool) -> None:
    work = _all(
        _write("src/pkg/foo.py", "def foo(x):\n    y = x + 2\n    return y - 1\n"),
        _write("tests/test_foo.py", "from pkg.foo import foo\n\n\ndef test_foo():\n    assert foo(1) == 2\n"),
    )
    assert repo(work, worktree=worktree) == []


def test_moving_a_finding_to_another_line_is_not_new(repo) -> None:
    dead = "def lonely():\n    return 1\n"
    repo(_write("src/pkg/lonely.py", dead))  # the dead symbol is new here (it is not on the base)
    assert repo(_write("src/pkg/lonely.py", "# a note\n\n" + dead)) == [("src/pkg/lonely.py", "lonely")]


def test_scan_leaves_the_audited_repository_untouched(repo, tmp_path: Path) -> None:
    repo(_write("src/pkg/main.py", MAIN_NO_CALL), worktree=True)
    status = subprocess.run(["git", "status", "--porcelain", "--ignored"], cwd=tmp_path, capture_output=True, text=True, check=True).stdout
    assert status.splitlines() == [" M src/pkg/main.py"]
    assert not (tmp_path / ".git" / "worktrees").exists()
