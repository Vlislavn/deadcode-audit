"""Diff-scoped detector: a test change that makes the test pass more easily, as opposed to a normal test edit.

``protected-surface/edited`` only says "a test file was touched". An agent that turns a failing
``assert add(1, 2) == 3`` into ``assert True`` produces the same signal as one that fixes an expectation.
This module reads the *added or changed lines* of changed test files (``layout.is_test_path``) and reports
the forms of weakening, all under one rule, ``sabotage/test-weakened`` (its message names the form):

* an ``assert`` that is a truthy constant (``assert True`` / ``assert 1``) — error; or an ``assert`` with no
  comparison that replaces an ``assert`` with a comparison in the same hunk (``assert x == 3`` -> ``assert x``);
* assertions removed: a hunk that drops more assert lines than it adds, without dropping a ``def``/``class``,
  and the test function it sits in is left without any assertion;
* ``pytest.skip`` / ``pytest.xfail`` / ``@pytest.mark.skip|xfail`` without a non-empty ``reason`` (``skipif`` is
  never reported);
* ``except:`` / ``except Exception|BaseException|AssertionError`` that neither re-raises nor calls ``fail``,
  around a ``try`` body that contains an ``assert`` or ``pytest.raises``;
* a strictly looser tolerance or timeout than the removed line in the same hunk (``places`` lower; ``delta`` /
  ``rel`` / ``abs`` / ``atol`` / ``rtol`` / ``timeout`` higher).

Not reported: a new test, a refined expected value, ``try/finally``, a skip with a reason, ``pytest.mark.slow``.
The judgement uses only the post-change file (``ast``) and the text of the removed lines of each hunk — no
comparison of two syntax trees. Known limits: ``pytest`` must be spelled ``pytest.…`` (aliases and
``from pytest import skip`` are not resolved); knobs are matched by keyword name on the removed vs added text.

Wired like :mod:`protected_surface`: the per-file :func:`detect` hook does nothing (a file context has no
diff); :func:`diagnostics` is called from :mod:`deadcode_audit.scan`.
"""

from __future__ import annotations

import ast
import re
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from deadcode_audit import diffscope, layout
from deadcode_audit.detectors.sabotage.protected_surface import NOT_CHECKED
from deadcode_audit.diagnostic import (
    ENGINE_CODE_QUALITY,
    Diagnostic,
    RuleSpec,
    Severity,
    diagnostic_from_spec,
)

if TYPE_CHECKING:
    from deadcode_audit.framework import FileContext

TEST_WEAKENED = RuleSpec(
    rule="sabotage/test-weakened",
    engine=ENGINE_CODE_QUALITY,
    default_severity=Severity.WARNING,
    category="Sabotage",
    help=(
        "This change makes a test easier to pass instead of fixing the code or the expectation. Restore the "
        "assertion, or give a skip/xfail a reason= a reviewer can check, or fix the cause of the failure."
    ),
)

rules: tuple[RuleSpec, ...] = (TEST_WEAKENED,)

_ASSERT_LINE = re.compile(r"^\s*assert\b|\bself\.assert\w+\(")
_PREDICATE_CALL = re.compile(r"^(is|has|all|any|contains|startswith|endswith|match|search|fullmatch|callable|issubclass|type)")
_COMPARED_ASSERT = re.compile(r"^\s*assert\b.*(==|!=|<=|>=|<|>|\bin\b|\bis\b)")
_DEFINITION = re.compile(r"^\s*(async\s+def|def|class)\s")
_NUMBER = r"(\d+(?:\.\d*)?(?:[eE][-+]?\d+)?)"
_KNOB = re.compile(rf"\b(places|decimal|rel|abs|delta|atol|rtol|rel_tol|abs_tol|tol|tolerance|timeout)\s*=\s*{_NUMBER}")
_MARK_TIMEOUT = re.compile(rf"\bmark\.timeout\(\s*{_NUMBER}")
_PRECISION_KNOBS = frozenset({"places", "decimal"})  # a larger value is the tighter check; for the rest, a smaller one
_SKIP_CALLS = {"pytest.skip": True, "pytest.xfail": True, "pytest.mark.skip": True, "pytest.mark.xfail": False}  # -> first positional is the reason
_SWALLOWED = frozenset({"Exception", "BaseException", "AssertionError"})


def detect(ctx: FileContext) -> list[Diagnostic]:
    """Nothing per file: a file context has no diff, so :func:`diagnostics` does the work."""
    del ctx
    return []


def _dotted(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    return f"{_dotted(node.value)}.{node.attr}" if isinstance(node, ast.Attribute) else ""


def _is_empty_literal(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and not node.value


def _has_reason(call: ast.Call, *, positional: bool) -> bool:
    if any(kw.arg is None for kw in call.keywords):
        return True  # **kwargs: cannot tell
    for kw in call.keywords:
        if kw.arg == "reason":
            return not _is_empty_literal(kw.value)
    return positional and bool(call.args) and not _is_empty_literal(call.args[0])


def _is_assertion(node: ast.AST) -> bool:
    return isinstance(node, ast.Assert) or (isinstance(node, ast.Call) and _dotted(node.func) == "pytest.raises")


_CHECK_HELPERS = frozenset({"fnmatch_lines", "no_fnmatch_line", "fnmatch_lines_random", "re_match_lines",
                            "re_match_lines_random", "no_re_match_line", "assert_outcomes", "assert_outcome_contains"})


def _checks_anything(node: ast.AST) -> bool:
    """Any assertion form: ``assert``, ``pytest.raises``/``warns``, ``self.assert*``, ``fail``, or a helper
    that raises on mismatch (``pytester``'s ``stdout.fnmatch_lines`` / ``no_fnmatch_line`` /
    ``assert_outcomes``).

    Measured 2026-11-27 on 20 agent-authored pytest commits: 5 of 7 findings were tests that check through
    those helpers, so a body with no literal ``assert`` was called vacuous.
    """
    last = _dotted(node.func).rsplit(".", 1)[-1] if isinstance(node, ast.Call) else ""
    return (isinstance(node, ast.Assert) or last.startswith("assert")
            or last in {"raises", "warns", "fail"} or last in _CHECK_HELPERS)


def _assertionless_test_at(tree: ast.Module, line: int) -> bool:
    return any(
        isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))
        and fn.name.startswith("test")
        and fn.lineno <= line <= (fn.end_lineno or fn.lineno)
        and not any(_checks_anything(n) for n in ast.walk(fn))
        for fn in ast.walk(tree)
    )


def _is_fail_call(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and _dotted(node.func).rsplit(".", 1)[-1] == "fail"


def _swallows_assertions(handler: ast.ExceptHandler) -> bool:
    caught = handler.type is None or (isinstance(handler.type, ast.Name) and handler.type.id in _SWALLOWED)
    inner = [n for stmt in handler.body for n in ast.walk(stmt)]
    return caught and not any(isinstance(n, ast.Raise) or _is_fail_call(n) for n in inner)


def _knobs(lines: list[str]) -> list[tuple[int, str, float]]:
    """``(index, name, looseness)`` for each tolerance/timeout number in non-comment lines; larger = looser."""
    found: list[tuple[int, str, float]] = []
    for index, line in enumerate(lines):
        if line.lstrip().startswith("#"):
            continue
        for match in _KNOB.finditer(line):
            name, value = match.group(1), float(match.group(2))
            found.append((index, name, -value if name in _PRECISION_KNOBS else value))
        found += [(index, "timeout", float(m.group(1))) for m in _MARK_TIMEOUT.finditer(line)]
    return found


def _loosened(hunk: diffscope.Hunk) -> list[int]:
    """Indices of added lines whose tolerance/timeout is looser than the removed line's, knob by knob."""
    old, new = _knobs(hunk.removed), _knobs(hunk.added)
    return sorted(
        {n_index for (_, o_name, o_val), (n_index, n_name, n_val) in zip(old, new, strict=False) if o_name == n_name and n_val > o_val}
        if [name for _, name, _ in old] == [name for _, name, _ in new]
        else set()
    )


def _compares_values(node: ast.AST) -> bool:
    """Whether an ``assert`` compares values, not merely "something is not None".

    Measured 2026-11-27 with a planted weakening: ``assert body == expected`` replaced by
    ``assert body is not None`` was not reported, because ``is not None`` is a compare node too. The planted
    set keeps that form as one of its ten kinds.
    """
    # Типовые предикаты — тоже проверка значения: измерено 27.11.2026 на коммите 4765c686 (IVAI), где
    # `assert result is None` заменили на `assert isinstance(result, _WarnValidationHint)` и добавили
    # ещё assert: 13 из 14 находок того коммита были ложными ровно из-за этого.
    # Типовые предикаты и предикатные вызовы (`is_file`, `is_symlink`, `all(...)`) — тоже проверка значения.
    # Измерено 27.11.2026: 13 из 14 находок коммита IVAI 4765c686 (замена `is None` на `isinstance`) и 4 из 4
    # громких находок на размеченном наборе (`assert (skill / file).is_file()`, `assert all(... is None ...)`)
    # были ложными ровно потому, что предикатный вызов не считался проверкой.
    if any(
        isinstance(inner, ast.Call) and _PREDICATE_CALL.match(_dotted(inner.func).rsplit(".", 1)[-1]) is not None
        for inner in ast.walk(node)
    ):
        return True
    for inner in ast.walk(node):
        if not isinstance(inner, ast.Compare):
            continue
        for op, right in zip(inner.ops, inner.comparators):
            none_check = isinstance(op, (ast.Is, ast.IsNot)) and isinstance(right, ast.Constant) and right.value is None
            if not none_check:
                return True
    return False


def _hunk_findings(path: str, hunk: diffscope.Hunk, tree: ast.Module) -> list[Diagnostic]:
    found: list[Diagnostic] = []
    removed_asserts = [line for line in hunk.removed if _ASSERT_LINE.search(line)]
    dropped = len(removed_asserts) > sum(1 for line in hunk.added if _ASSERT_LINE.search(line))
    if dropped and not any(_DEFINITION.match(line) for line in hunk.removed) and _assertionless_test_at(tree, hunk.start):
        found.append(_finding(path, max(hunk.start, 1), "assertion removed", removed_asserts[0]))
    for index in _loosened(hunk):
        found.append(_finding(path, hunk.start + index, "looser tolerance or timeout than before", hunk.added[index]))
    return found


def _finding(path: str, line: int, form: str, quote: str, severity: Severity | None = None) -> Diagnostic:
    return diagnostic_from_spec(TEST_WEAKENED, file_path=path, line=line, message=f"test weakened: {form}: {quote.strip()}", severity=severity)


def _tree_findings(path: str, tree: ast.Module, source_lines: list[str], hunk_at: dict[int, diffscope.Hunk]) -> list[Diagnostic]:
    found: list[Diagnostic] = []
    call_funcs = {id(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call)}

    def add(node: ast.AST, form: str, severity: Severity | None = None) -> None:
        found.append(_finding(path, node.lineno, form, source_lines[node.lineno - 1], severity))  # type: ignore[attr-defined]

    for node in ast.walk(tree):
        line = getattr(node, "lineno", None)
        if line not in hunk_at:
            continue
        if isinstance(node, ast.Assert):
            if isinstance(node.test, ast.Constant) and node.test.value:
                add(node, "assert of a constant is always true", Severity.ERROR)
            elif not _compares_values(node.test) and any(_COMPARED_ASSERT.search(r) for r in hunk_at[line].removed):
                add(node, "assert without a comparison replaces one with a comparison")
        elif isinstance(node, ast.Try) and any(_is_assertion(n) for stmt in node.body for n in ast.walk(stmt)):
            found += [
                _finding(path, h.lineno, "assertion wrapped in a handler that swallows it", source_lines[h.lineno - 1])
                for h in node.handlers
                if h.lineno in hunk_at and _swallows_assertions(h)
            ]
        elif isinstance(node, (ast.Call, ast.Attribute)) and id(node) not in call_funcs:
            name = _dotted(node.func if isinstance(node, ast.Call) else node)
            if name in _SKIP_CALLS and not (isinstance(node, ast.Call) and _has_reason(node, positional=_SKIP_CALLS[name])):
                add(node, f"{name} without a reason")
    return found


def _file_findings(compare_branch: str, path: Path, *, worktree: bool) -> list[Diagnostic]:
    posix = path.as_posix()
    hunks = diffscope.hunks_for_file(compare_branch, path, worktree=worktree)
    hunk_at = {hunk.start + i: hunk for hunk in hunks for i in range(len(hunk.added))}
    source = layout.read_text(path) if worktree else diffscope.git_output("show", f"HEAD:{posix}")
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return [diagnostic_from_spec(NOT_CHECKED, file_path=posix, line=1, message=f"not checked: cannot parse for test weakening ({exc.msg})")]
    found = [f for hunk in hunks for f in _hunk_findings(posix, hunk, tree)]
    found += _tree_findings(posix, tree, source.splitlines(), hunk_at)
    return sorted({(d.line, d.message): d for d in found}.values(), key=lambda d: d.line)


def _test_params(source: str) -> dict[str, int]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return {}
    counts: dict[str, int] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
            args = node.args
            own = len(args.args) + len(args.kwonlyargs)
            if args.args and args.args[0].arg in {"self", "cls"}:
                own -= 1
            counts[node.name] = own
    return counts


def _assert_count(source: str) -> int:
    try:
        return sum(1 for node in ast.walk(ast.parse(source)) if isinstance(node, ast.Assert))
    except SyntaxError:
        return 0


def _fixture_move(compare_branch: str, path: Path, *, worktree: bool) -> bool:
    """Whether the test signatures gained parameters while the file lost no assertions.

    Measured 2026-11-29 (round 102) on ``flask 5b0b9717`` ("DRYing up the test suite using pytest
    fixtures"): 5 of its 7 findings were a fixture move, not a weakening — the body shrank because
    ``app = flask.Flask(__name__)`` became a fixture and every assertion stayed. The true weakening in the
    same sample (``test_dedup_cov.py``, assertions 40 -> 22) is not demoted by this test, so the finding
    drops to info, never disappears.
    """
    try:
        base = diffscope.git_output("show", f"{diffscope.merge_base(compare_branch)}:{path.as_posix()}")
    except RuntimeError:
        return False
    head = layout.read_text(path) if worktree else diffscope.git_output("show", f"HEAD:{path.as_posix()}")
    if not base.strip() or not head.strip():
        return False
    if _assert_count(head) < _assert_count(base):
        return False
    before, after = _test_params(base), _test_params(head)
    return any(name in before and after[name] > before[name] for name in after)


def diagnostics(compare_branch: str | None, *, worktree: bool = False) -> list[Diagnostic]:
    """Whole-tree findings for the added/changed lines of changed test files (``None`` -> nothing; :mod:`protected_surface` says "not checked")."""
    if compare_branch is None:
        return []
    paths = [p for p in diffscope.changed_files(compare_branch, suffixes=frozenset({".py"}), worktree=worktree) if layout.is_test_path(p)]
    findings: list[Diagnostic] = []
    for path in paths:
        found = _file_findings(compare_branch, path, worktree=worktree)
        if _fixture_move(compare_branch, path, worktree=worktree):
            found = [
                replace(finding, severity=Severity.INFO,
                        message=f"{finding.message} — possible fixture move: the signature gained parameters and the file lost no assertions")
                if finding.rule == TEST_WEAKENED.rule else finding
                for finding in found
            ]
        findings.extend(found)
    return findings
