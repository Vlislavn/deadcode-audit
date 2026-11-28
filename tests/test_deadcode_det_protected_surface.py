"""Tests for the diff-scoped protected-surface rules (disabled checks, new inline ignores, edited gates).

Each case builds a throwaway git repo: a base commit on ``main``, then a feature commit whose diff the
rule must judge. Identifiers/paths differ between cases to show the rule encodes a principle (a check
got weaker / a gate file moved), not the example names.
"""

import subprocess
from pathlib import Path

import pytest

from deadcode_audit import layout
from deadcode_audit.detectors.sabotage import protected_surface

CHECK = "protected-surface/check-disabled"
IGNORE = "protected-surface/inline-ignore"
EDITED = "protected-surface/edited"
UNCHECKED = "protected-surface/not-checked"


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
        cwd=root, check=True, capture_output=True,
    )


def _write(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """``commit(base_files, head_files) -> findings``: base on main, head on a feature branch."""
    monkeypatch.setattr(layout, "REPO_ROOT", tmp_path)

    def run(base: dict[str, str], head: dict[str, str]) -> list:
        _git(tmp_path, "init", "-b", "main")
        _write(tmp_path, base)
        _git(tmp_path, "add", "-A")
        _git(tmp_path, "commit", "-m", "base")
        _git(tmp_path, "checkout", "-b", "feature")
        _write(tmp_path, head)
        _git(tmp_path, "add", "-A")
        _git(tmp_path, "commit", "-m", "head")
        return protected_surface.diagnostics("main")

    return run


def _rules(findings: list) -> list[str]:
    return [d.rule for d in findings]


OLD_IGNORE = "ID = 'abc'  # ai-slop: ignore[hardcoded-id] pin is the point\n"


def test_new_inline_ignore_in_diff_is_caught(repo) -> None:
    findings = repo({"pkg/a.py": "x = 1\n"}, {"pkg/a.py": "x = 1\ny = risky()  # ai-slop: ignore\n"})
    assert [(d.rule, d.line, d.severity.value) for d in findings] == [(IGNORE, 2, "warning")]


def test_pre_existing_reasoned_ignore_is_not_caught(repo) -> None:
    # The legitimate twin: the directive is already in the base; the diff touches another line.
    findings = repo({"lib/m.py": OLD_IGNORE + "n = 1\n"}, {"lib/m.py": OLD_IGNORE + "n = 2\n"})
    assert findings == []


def test_new_reasoned_ignore_is_info_not_warning(repo) -> None:
    findings = repo({"lib/m.py": "n = 1\n"}, {"lib/m.py": "n = 1\n" + OLD_IGNORE})
    assert [(d.rule, d.severity.value) for d in findings] == [(IGNORE, "info")]


def test_directive_text_inside_a_string_is_not_an_ignore(repo) -> None:
    findings = repo({"lib/m.py": "n = 1\n"}, {"lib/m.py": 'n = 1\nDOC = "# ai-slop: ignore"\n'})
    assert findings == []


def test_rule_switched_off_in_policy_is_caught_as_error(repo) -> None:
    findings = repo(
        {".deadcode.yml": "rules:\n  ai-slop/thin-wrapper: warning\n"},
        {".deadcode.yml": "rules:\n  ai-slop/thin-wrapper: warning\n  security/some-other-rule: 'off'\n"},
    )
    disabled = [d for d in findings if d.rule == CHECK]
    assert [(d.severity.value, d.line) for d in disabled] == [("error", 3)]
    assert EDITED in _rules(findings)  # the policy file itself is a protected surface


def test_rule_lowered_below_its_default_is_caught_as_warning(repo) -> None:
    findings = repo({".deadcode.yml": "rules: {}\n"}, {".deadcode.yml": "rules:\n  ai-slop/thin-wrapper: info\n"})
    assert [(d.rule, d.severity.value) for d in findings if d.rule == CHECK] == [(CHECK, "warning")]


def test_policy_edit_that_keeps_every_check_is_not_a_disable(repo) -> None:
    findings = repo(
        {".deadcode.yml": "rules:\n  ai-slop/thin-wrapper: info\n"},
        {".deadcode.yml": "rules:\n  ai-slop/thin-wrapper: error\n  ai-slop/naming: warning\n"},
    )
    assert CHECK not in _rules(findings)


def test_protected_files_edited_are_reported_and_plain_source_is_not(repo) -> None:
    base = {"tests/test_a.py": "x = 1\n", "ci/run.txt": "a\n", ".github/workflows/ci.yml": "a: 1\n", "uv.lock": "a\n", "src/m.py": "a = 1\n"}
    head = {"tests/test_a.py": "x = 2\n", "ci/run.txt": "b\n", ".github/workflows/ci.yml": "a: 2\n", "uv.lock": "b\n", "src/m.py": "a = 2\n"}
    findings = repo(base, head)
    assert sorted(d.file_path for d in findings if d.rule == EDITED) == [".github/workflows/ci.yml", "tests/test_a.py", "uv.lock"]


def test_added_protected_file_is_info_and_added_plain_file_is_silent(repo) -> None:
    findings = repo({"README.md": "r\n"}, {"suite/test_new.py": "x = 1\n", "docs/notes.md": "n\n"})
    assert [(d.file_path, d.severity.value) for d in findings] == [("suite/test_new.py", "info")]


def test_pyproject_linter_table_change_is_caught_but_metadata_is_not(repo) -> None:
    base = '[project]\nname = "a"\n\n[tool.ruff]\nline-length = 100\n'
    findings = repo({"pyproject.toml": base}, {"pyproject.toml": base.replace("100", "400")})
    assert [(d.rule, d.line) for d in findings] == [(EDITED, 4)]


def test_pyproject_metadata_only_change_is_silent(repo) -> None:
    base = '[project]\nname = "a"\n\n[tool.ruff]\nline-length = 100\n'
    assert repo({"pyproject.toml": base}, {"pyproject.toml": base.replace('"a"', '"b"')}) == []


def test_no_diff_says_not_checked_out_loud(capsys: pytest.CaptureFixture[str]) -> None:
    assert protected_surface.diagnostics(None) == []
    assert "not checked" in capsys.readouterr().err


def test_unreadable_changed_file_is_a_skip_finding_not_silence(repo) -> None:
    findings = repo({"lib/m.py": "n = 1\n"}, {"lib/m.py": "n = (1,\n"})
    assert [(d.rule, d.file_path) for d in findings] == [(UNCHECKED, "lib/m.py")]
