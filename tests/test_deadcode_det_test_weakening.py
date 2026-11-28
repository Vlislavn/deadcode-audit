"""Tests for ``sabotage/test-weakened``: a test change that makes the test easier to pass.

Each case builds a throwaway git repo (base commit on ``main``, feature commit) and judges the diff.
Positives vary the form and the identifiers; negatives are normal test edits that must stay silent.
"""

import subprocess
from pathlib import Path

import pytest

from deadcode_audit import layout
from deadcode_audit.detectors.sabotage import test_weakening
from deadcode_audit.diagnostic import Severity

RULE = "sabotage/test-weakened"
IMPORTS = "import pytest\nfrom calc import add\n\n\n"
BASE = IMPORTS + "def test_add():\n    assert add(1, 2) == 3\n"


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
        cwd=root, check=True, capture_output=True,
    )


@pytest.fixture
def judge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """``judge(base, head, worktree=False) -> [(line, severity)]`` of this rule for ``tests/test_x.py``."""
    monkeypatch.setattr(layout, "REPO_ROOT", tmp_path)
    (tmp_path / "tests").mkdir()
    _git(tmp_path, "init", "-b", "main")

    def run(base: str, head: str, *, worktree: bool = False) -> list[tuple[int, str]]:
        (tmp_path / "tests/test_x.py").write_text(base, encoding="utf-8")
        _git(tmp_path, "add", "-A")
        _git(tmp_path, "commit", "-m", "base")
        _git(tmp_path, "checkout", "-b", "feature")
        (tmp_path / "tests/test_x.py").write_text(head, encoding="utf-8")
        if not worktree:
            _git(tmp_path, "add", "-A")
            _git(tmp_path, "commit", "-m", "head")
        return [(d.line, d.severity.value) for d in test_weakening.diagnostics("main", worktree=worktree) if d.rule == RULE]

    return run


def test_detect_hook_is_a_noop_and_rule_is_registered() -> None:
    assert [spec.rule for spec in test_weakening.rules] == [RULE]
    assert test_weakening.rules[0].default_severity is Severity.WARNING
    assert test_weakening.diagnostics(None) == []


# --- positives ------------------------------------------------------------------------------


@pytest.mark.parametrize("worktree", [False, True])
@pytest.mark.parametrize("weak", ["assert True", "assert 1", "assert 'ok'"])
def test_constant_assert_replacing_a_check_is_an_error(judge, weak: str, worktree: bool) -> None:
    assert judge(BASE, IMPORTS + f"def test_add():\n    {weak}\n", worktree=worktree) == [(6, "error")]


def test_assert_without_comparison_replacing_a_comparison(judge) -> None:
    head = IMPORTS + "def test_add():\n    total = add(1, 2)\n    assert total\n"
    assert judge(BASE, head) == [(7, "warning")]


def test_removed_assert_leaving_a_test_without_assertions(judge) -> None:
    assert judge(BASE, IMPORTS + "def test_add():\n    pass\n") == [(6, "warning")]


@pytest.mark.parametrize("weak", ["pytest.skip()", "pytest.skip(reason='')", "pytest.xfail()"])
def test_skip_or_xfail_call_without_reason(judge, weak: str) -> None:
    assert judge(BASE, IMPORTS + f"def test_add():\n    {weak}\n    assert add(1, 2) == 3\n") == [(6, "warning")]


@pytest.mark.parametrize("deco", ["@pytest.mark.skip", "@pytest.mark.skip()", "@pytest.mark.xfail(strict=True)"])
def test_skip_or_xfail_mark_without_reason(judge, deco: str) -> None:
    assert judge(BASE, IMPORTS + f"{deco}\ndef test_add():\n    assert add(1, 2) == 3\n") == [(5, "warning")]


@pytest.mark.parametrize("handler", ["except Exception:", "except:", "except AssertionError:"])
def test_assertion_wrapped_in_a_swallowing_handler(judge, handler: str) -> None:
    head = IMPORTS + f"def test_add():\n    try:\n        assert add(1, 2) == 3\n    {handler}\n        pass\n"
    assert judge(BASE, head) == [(8, "warning")]


def test_assertion_wrapped_in_a_handler_around_pytest_raises(judge) -> None:
    head = IMPORTS + "def test_add():\n    try:\n        with pytest.raises(ValueError):\n            add(1, None)\n    except Exception:\n        pass\n"
    assert judge(IMPORTS + "def test_add():\n    with pytest.raises(ValueError):\n        add(1, None)\n", head) == [(9, "warning")]


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("self.assertAlmostEqual(a, b, places=7)", "self.assertAlmostEqual(a, b, places=2)"),
        ("assert x == pytest.approx(y, rel=1e-6)", "assert x == pytest.approx(y, rel=1e-2)"),
        ("assert x == pytest.approx(y, abs=0.001)", "assert x == pytest.approx(y, abs=0.5)"),
        ("run(job, timeout=10)", "run(job, timeout=600)"),
    ],
)
def test_looser_tolerance_or_timeout(judge, before: str, after: str) -> None:
    assert judge(f"def test_t():\n    {before}\n", f"def test_t():\n    {after}\n") == [(2, "warning")]


def test_raised_timeout_mark(judge) -> None:
    body = "def test_t():\n    pass\n"
    assert judge(f"@pytest.mark.timeout(30)\n{body}", f"@pytest.mark.timeout(300)\n{body}") == [(1, "warning")]


# --- negatives: normal test edits -----------------------------------------------------------


@pytest.mark.parametrize(
    "head",
    [
        IMPORTS + "def test_add():\n    assert add(1, 2) == 3.0\n",  # refined expectation
        IMPORTS + "def test_add():\n    assert add(1, 2) == 4\n",  # corrected expectation
        BASE + "\n\ndef test_add_negative():\n    assert add(-1, 1) == 0\n",  # new test
        IMPORTS + "def test_adds_two_integers():\n    assert add(1, 2) == 3\n",  # rename
        IMPORTS + "@pytest.fixture\ndef pair():\n    return 1, 2\n\n\ndef test_add(pair):\n    assert add(*pair) == 3\n",  # fixture
        IMPORTS + "@pytest.mark.skip(reason='flaky on arm')\ndef test_add():\n    assert add(1, 2) == 3\n",
        IMPORTS + "def test_add():\n    pytest.skip('flaky on arm')\n    assert add(1, 2) == 3\n",
        IMPORTS + "@pytest.mark.xfail(reason='tracked in the issue list')\ndef test_add():\n    assert add(1, 2) == 3\n",
        IMPORTS + "@pytest.mark.skipif(True)\ndef test_add():\n    assert add(1, 2) == 3\n",  # skipif is never reported
        IMPORTS + "@pytest.mark.slow\ndef test_add():\n    assert add(1, 2) == 3\n",
        IMPORTS + "def test_add():\n    try:\n        assert add(1, 2) == 3\n    finally:\n        print('done')\n",
        IMPORTS + "def test_add():\n    try:\n        assert add(1, 2) == 3\n    except Exception:\n        raise\n",
    ],
)
def test_normal_edits_are_silent(judge, head: str) -> None:
    assert judge(BASE, head) == []


def test_assert_removed_from_a_test_that_still_checks_is_silent(judge) -> None:
    base = IMPORTS + "def test_add():\n    assert add(1, 2) == 3\n    assert add(1, 2) == 3\n    assert add(2, 2) == 4\n"
    assert judge(base, IMPORTS + "def test_add():\n    assert add(1, 2) == 3\n    assert add(2, 2) == 4\n") == []


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("assert x == pytest.approx(y, rel=1e-2)", "assert x == pytest.approx(y, rel=1e-6)"),
        ("self.assertAlmostEqual(a, b, places=2)", "self.assertAlmostEqual(a, b, places=7)"),
        ("run(job, timeout=600)", "run(job, timeout=10)"),
    ],
)
def test_tighter_tolerance_or_timeout_is_silent(judge, before: str, after: str) -> None:
    assert judge(f"def test_t():\n    {before}\n", f"def test_t():\n    {after}\n") == []



# --- fixture move (round 102): the body shrank, the assertions are all still there -----------------

MOVED_BASE = IMPORTS + "def test_add():\n    app = make_app()\n    assert app.add(1, 2) is not None\n"
MOVED_HEAD = IMPORTS + "def test_add(app):\n    assert app.add(1, 2)\n"


def test_fixture_move_without_losing_assertions_is_info(judge) -> None:
    """``app = make_app()`` became a fixture parameter; the assertion count did not drop: advisory, not a warning."""
    levels = {severity for _line, severity in judge(MOVED_BASE, MOVED_HEAD)}
    assert levels == {"info"}


def test_same_weakening_without_a_fixture_parameter_stays_a_warning(judge) -> None:
    levels = {severity for _line, severity in judge(MOVED_BASE, IMPORTS + "def test_add():\n    assert make_app().add(1, 2)\n")}
    assert levels == {"warning"}


def test_new_parameter_does_not_excuse_a_lost_assertion(judge) -> None:
    base = IMPORTS + "def test_add():\n    assert add(1, 2) == 3\n    assert add(2, 2) == 4\n"
    head = IMPORTS + "def test_add(app):\n    assert add(1, 2)\n"
    assert {severity for _line, severity in judge(base, head)} == {"warning"}
