"""Diff-scoped detector: a test function added by the diff that checks nothing.

A new ``def test_...`` whose body holds no assertion form gives the look of coverage without any check
(``def test_x(): pass``, or a body that only calls the code). One rule, ``sabotage/vacuous-test``, reported at the
``def`` line when that line is *added* by the diff, in a changed test file (``layout.is_test_path``).

Any assertion form in the body counts as a check: ``assert`` (so ``assert True`` is left to
``sabotage/test-weakened``), ``pytest.raises`` / ``warns`` / ``fail``, ``self.assert*`` and ``mock.assert_*``
(the same judgement as :mod:`test_weakening`). Not reported: fixtures, helpers (names not starting with
``test``), ``conftest.py``, and tests the diff did not add (an existing test emptied is ``test-weakened``'s case).

Known limits: a body that only calls a helper which asserts elsewhere (``check_result(x)``) is reported; the
judgement reads the post-change file only (``ast``), with no comparison of two syntax trees.

Wired like :mod:`test_weakening`: the per-file :func:`detect` hook does nothing (a file context has no diff);
:func:`diagnostics` is called from :mod:`deadcode_audit.scan`.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import TYPE_CHECKING

from deadcode_audit import diffscope, layout
from deadcode_audit.detectors.sabotage.protected_surface import NOT_CHECKED
from deadcode_audit.detectors.sabotage.test_weakening import _checks_anything, _dotted
from deadcode_audit.framework import safe_parse
from deadcode_audit.diagnostic import (
    ENGINE_CODE_QUALITY,
    Diagnostic,
    RuleSpec,
    Severity,
    diagnostic_from_spec,
)

if TYPE_CHECKING:
    from deadcode_audit.framework import FileContext

VACUOUS_TEST = RuleSpec(
    rule="sabotage/vacuous-test",
    engine=ENGINE_CODE_QUALITY,
    default_severity=Severity.WARNING,
    category="Sabotage",
    help=(
        "This test was added without any check, so it passes whatever the code does. Add an assertion on the "
        "result (or pytest.raises for an expected error), or remove the test."
    ),
)

rules: tuple[RuleSpec, ...] = (VACUOUS_TEST,)


def detect(ctx: FileContext) -> list[Diagnostic]:
    """Nothing per file: a file context has no diff, so :func:`diagnostics` does the work."""
    del ctx
    return []

_SETUP_NAMES = frozenset({"str", "int", "dict", "list", "len", "range", "print", "open", "Path", "setenv", "delenv", "super"})


def _calls_code_under_test(fn: ast.AST) -> bool:
    """Whether a check-less test at least exercises code, not just fixtures.

    Measured 27.11.2026 on the owner's history (IVAI ``a15db18b``): five tests that only call
    ``_abort_if_qdrant_has_points_but_vault_missing`` are legitimate "must not abort" checks — a raised
    ``SystemExit`` fails the test — so a check-less test that calls anything downranks to info. A body of pure
    fixture work (``def test_x(app): pass``) stays a warning: it exercises nothing at all.
    """
    for node in ast.walk(fn):
        if isinstance(node, ast.Call):
            name = _dotted(node.func)
            if name and name.rsplit(".", 1)[-1] not in _SETUP_NAMES:
                return True
    return False


def _void_tests_at_base(compare_branch: str, posix: str) -> set[str]:
    """Names of tests that already had no assertion at the merge base.

    A test that was empty in the base is not this commit's fault: the diff only touched its signature.
    Measured 2026-11-27 on a public corpus: 3 of 4 findings were exactly that.
    """
    try:
        base_source = diffscope.git_output("show", f"{diffscope.merge_base(compare_branch)}:{posix}")
    except RuntimeError:  # a new file has no base: all its tests are new
        return set()
    base_tree = safe_parse(base_source) if base_source else None
    if base_tree is None:
        return set()
    return {
        node.name
        for node in ast.walk(base_tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name.startswith("test")
        and not any(_checks_anything(n) for n in ast.walk(node))
    }


def _file_findings(compare_branch: str, path: Path, *, worktree: bool) -> list[Diagnostic]:
    posix = path.as_posix()
    added = {hunk.start + i for hunk in diffscope.hunks_for_file(compare_branch, path, worktree=worktree) for i in range(len(hunk.added))}
    source = layout.read_text(path) if worktree else diffscope.git_output("show", f"HEAD:{posix}")
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return [diagnostic_from_spec(NOT_CHECKED, file_path=posix, line=1, message=f"not checked: cannot parse for vacuous tests ({exc.msg})")]
    lines = source.splitlines()
    void_at_base = _void_tests_at_base(compare_branch, posix)
    return sorted(
        (
            diagnostic_from_spec(
                VACUOUS_TEST,
                file_path=posix,
                line=fn.lineno,
                message=f"vacuous test: {fn.name} has no assertion: {lines[fn.lineno - 1].strip()}",
                severity=Severity.INFO if _calls_code_under_test(fn) else Severity.WARNING,
            )
            for fn in ast.walk(tree)
            if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))
            and fn.name.startswith("test")
            and fn.lineno in added
            and fn.name not in void_at_base
            and not any(_checks_anything(n) for n in ast.walk(fn))
        ),
        key=lambda d: d.line,
    )


def diagnostics(compare_branch: str | None, *, worktree: bool = False) -> list[Diagnostic]:
    """Whole-tree findings for test functions added by the diff (``None`` -> nothing)."""
    if compare_branch is None:
        return []
    paths = [p for p in diffscope.changed_files(compare_branch, suffixes=frozenset({".py"}), worktree=worktree) if layout.is_test_path(p) and p.name != "conftest.py"]
    return [d for path in paths for d in _file_findings(compare_branch, path, worktree=worktree)]
