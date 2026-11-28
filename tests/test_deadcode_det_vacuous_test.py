"""Tests for ``sabotage/vacuous-test``: a test function added by the diff that checks nothing.

Each case builds a throwaway git repo (base commit on ``main``, feature commit) and judges the diff.
"""

import subprocess
from pathlib import Path

import pytest

from deadcode_audit import layout
from deadcode_audit.detectors.sabotage import vacuous_test
from deadcode_audit.diagnostic import Severity

RULE = "sabotage/vacuous-test"
IMPORTS = "import pytest\nfrom calc import add\n\n\n"
BASE = IMPORTS + "def test_add():\n    assert add(1, 2) == 3\n"
NEW_AT = len(BASE.splitlines()) + 3  # line of a `def` appended after two blank lines


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
        cwd=root, check=True, capture_output=True,
    )


@pytest.fixture
def judge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """``judge(head, base=BASE, worktree=False, name="test_x.py") -> [(line, severity, message)]`` of this rule."""
    monkeypatch.setattr(layout, "REPO_ROOT", tmp_path)
    (tmp_path / "tests").mkdir()
    _git(tmp_path, "init", "-b", "main")

    def run(head: str, *, base: str = BASE, worktree: bool = False, name: str = "test_x.py") -> list[tuple[int, str, str]]:
        target = tmp_path / "tests" / name
        target.write_text(base, encoding="utf-8")
        _git(tmp_path, "add", "-A")
        _git(tmp_path, "commit", "-m", "base")
        _git(tmp_path, "checkout", "-b", "feature")
        target.write_text(head, encoding="utf-8")
        if not worktree:
            _git(tmp_path, "add", "-A")
            _git(tmp_path, "commit", "-m", "head")
        return [(d.line, d.severity.value, d.message) for d in vacuous_test.diagnostics("main", worktree=worktree) if d.rule == RULE]

    return run


def _added(body: str) -> str:
    return BASE + "\n\n" + body


def test_detect_hook_is_a_noop_and_rule_is_registered() -> None:
    assert [spec.rule for spec in vacuous_test.rules] == [RULE]
    assert vacuous_test.rules[0].default_severity is Severity.WARNING
    assert vacuous_test.diagnostics(None) == []


# --- positives ------------------------------------------------------------------------------


@pytest.mark.parametrize("worktree", [False, True])
def test_added_pass_body_is_reported_with_line_and_quote(judge, worktree: bool) -> None:
    assert judge(_added("def test_nothing():\n    pass\n"), worktree=worktree) == [
        (NEW_AT, "warning", "vacuous test: test_nothing has no assertion: def test_nothing():")
    ]


@pytest.mark.parametrize("body", ["    add(2, 2)\n", "    x = add(2, 2)\n    print(x)\n", "    ...\n"])
def test_added_body_without_a_check(judge, body: str) -> None:
    assert [line for line, *_ in judge(_added(f"def test_two():\n{body}"))] == [NEW_AT]


def test_parametrized_test_with_one_call_and_no_assert(judge) -> None:
    head = _added("@pytest.mark.parametrize('a', [1, 2])\ndef test_many(a):\n    add(a, a)\n")
    assert [line for line, *_ in judge(head)] == [NEW_AT + 1]


def test_async_and_method_tests(judge) -> None:
    head = _added("class TestCalc:\n    def test_a(self):\n        pass\n\n    async def test_b(self):\n        await add(1, 1)\n")
    assert [line for line, *_ in judge(head)] == [NEW_AT + 1, NEW_AT + 4]


def test_only_the_added_vacuous_test_is_reported(judge) -> None:
    base = BASE + "\n\ndef test_old():\n    pass\n"
    head = base + "\n\ndef test_new():\n    pass\n"
    assert [line for line, *_ in judge(head, base=base)] == [len(base.splitlines()) + 3]


# --- negatives ------------------------------------------------------------------------------


def test_assert_true_is_left_to_test_weakened(judge) -> None:
    assert judge(_added("def test_ok():\n    assert True\n")) == []


@pytest.mark.parametrize(
    "body",
    [
        "def test_two():\n    assert add(2, 2) == 4\n",
        "def test_err():\n    with pytest.raises(TypeError):\n        add(1, None)\n",
        "def test_warn():\n    with pytest.warns(UserWarning):\n        add(1, 1)\n",
        "def test_fail():\n    pytest.fail('boom')\n",
        "def test_mock(m):\n    add(1, 1)\n    m.assert_called_once()\n",
        "@pytest.mark.parametrize('a', [1, 2])\ndef test_many(a):\n    assert add(a, a) == 2 * a\n",
        "class TestCalc(unittest.TestCase):\n    def test_a(self):\n        self.assertEqual(add(1, 1), 2)\n",
        "class TestCalc(unittest.TestCase):\n    def test_a(self):\n        with self.assertRaises(TypeError):\n            add(1, None)\n",
        "@pytest.fixture\ndef pair():\n    return 1, 2\n",
        "def make_pair():\n    return 1, 2\n",
    ],
)
def test_checked_tests_fixtures_and_helpers_are_silent(judge, body: str) -> None:
    assert judge(_added(body)) == []


def test_conftest_is_skipped(judge) -> None:
    assert judge(_added("def test_nothing():\n    pass\n"), name="conftest.py") == []


@pytest.mark.parametrize(
    "head",
    [
        BASE + "\n\ndef test_add_negative():\n    assert add(-1, 1) == 0\n",  # new test with assert
        IMPORTS + "@pytest.fixture\ndef pair():\n    return 1, 2\n\n\ndef test_add(pair):\n    assert add(*pair) == 3\n",  # fixture added
        IMPORTS + "def test_add():\n    assert add(1, 2) == 4\n",  # corrected expectation
    ],
)
def test_normal_diffs_report_nothing(judge, head: str) -> None:
    assert judge(head) == []


def test_syntax_error_is_reported_as_not_checked(judge, tmp_path: Path) -> None:
    judge("def test_x(:\n")  # builds the repo; the rule itself stays silent
    found = vacuous_test.diagnostics("main")
    assert [(d.rule, d.severity.value) for d in found] == [("protected-surface/not-checked", "info")]
