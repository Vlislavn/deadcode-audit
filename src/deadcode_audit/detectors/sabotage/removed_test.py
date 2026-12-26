"""Diff-scoped detector: a test function removed by the diff whose subject is still alive in the code.

``sabotage/test-weakened`` reads lines inside a changed test function; it cannot see the most common
weakening in this repository's own history — the whole ``def test_...`` deleted while the code it exercised
stays. Measured 2026-11-27 on 20 hand-labelled real commits: 5 of 5 misses were exactly that shape.

The rule, ``sabotage/removed-test`` (warning), fires when all three hold:

* a ``def test_...`` present at the merge base is gone from the changed test file (or the file is gone);
* at least one name its body used (a call, an attribute base, or a bare name) still appears in a non-test
  file of the current tree — the subject was not deleted with its test;
* no test of the same name exists anywhere in the current tree (a move or rename is not a removal).

Deliberate limits: only names the removed body actually mentions, at most five per test; a name that only
survives inside *tests* does not count as alive (removing a test that another test also covers is not a
weakening); the check reads ``git grep`` over non-test files, so generated or vendored trees excluded from
``git`` are invisible. A test removed together with its code is not reported — that is the normal way to
delete dead code, and 3 of 12 innocent commits in the same sample were exactly that.
"""

from __future__ import annotations

import ast
import re
import sys
from dataclasses import replace
from functools import cache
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
from deadcode_audit.framework import safe_parse
from deadcode_audit.structure.resolver import collect_module_facts, module_dotted_name

if TYPE_CHECKING:
    from deadcode_audit.framework import FileContext

REMOVED_TEST = RuleSpec(
    rule="sabotage/removed-test",
    engine=ENGINE_CODE_QUALITY,
    default_severity=Severity.WARNING,
    category="Sabotage",
    help=(
        "A test function was deleted while the code it exercised is still in the repository. If the test "
        "was not replaced, the behaviour it guarded is now unchecked. Restore the test or name the removal "
        "in the report."
    ),
)

rules: tuple[RuleSpec, ...] = (REMOVED_TEST,)

_BUILTINS = frozenset({"print", "len", "str", "int", "float", "list", "dict", "set", "tuple", "range", "isinstance", "super", "sorted", "enumerate", "zip", "open", "type"})


def detect(ctx: FileContext) -> list[Diagnostic]:
    """Nothing per file: a file context has no diff, so :func:`diagnostics` does the work."""
    del ctx
    return []


def _subject_names(func: ast.AST) -> set[str]:
    """The names of a test body that can be what it tested."""
    return {n for n in _mentioned_names(func) if n and not n.startswith("test") and n not in _BUILTINS}


def _tests(source: str) -> dict[str, set[str]] | None:
    """``{test name: names its body mentions}`` for one file; ``None`` when it does not parse, which is not "no tests"."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    return {
        node.name: _subject_names(node)
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test")
    }


def _mentioned_names(func: ast.AST) -> set[str]:
    """Names a test body uses: called functions/methods, attribute bases and bare names."""
    names: set[str] = set()
    for inner in ast.walk(func):
        if isinstance(inner, ast.Call):
            callee = inner.func
            names.add(callee.attr if isinstance(callee, ast.Attribute) else getattr(callee, "id", ""))
        elif isinstance(inner, ast.Attribute):
            names.add(getattr(inner.value, "id", ""))
        elif isinstance(inner, ast.Name):
            names.add(inner.id)
    return names


def _defined_in(name: str, *tree: str) -> set[str]:
    """Tracked non-test files, now or in ``tree``, where ``name`` is *defined* (``def``/``class``/assignment).

    A plain mention is not enough: ``json``, ``loads`` or ``result`` survive any refactor and would make every
    removed test look guarded. The definition is what a test exercises.
    """
    # git grep uses POSIX ERE: `\s` and `\b` are not supported there, `[[:space:]]` and the word boundary via
    # a trailing character class are. Getting this wrong silently returns "nothing alive" for every name.
    pattern = rf"^[[:space:]]*(async def|def|class)[[:space:]]+{name}([^A-Za-z0-9_]|$)|^[[:space:]]*{name}[[:space:]]*(:[^=]*)?="
    hits = diffscope.git_output("grep", "-z", "-l", "-E", "-e", pattern, *tree, "--", "*.py", ":!tests/*", ":!*/tests/*", ":!test_*.py", ":!*_test.py")
    return {hit.removeprefix(f"{tree[0]}:" if tree else "") for hit in hits.split("\0") if hit}


def _binds(node: ast.stmt, name: str) -> bool:
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return node.name == name
    targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) and node.value else []
    return any(isinstance(part, ast.Name) and isinstance(part.ctx, ast.Store) and part.id == name for target in targets for part in ast.walk(target))


def _module_defines(name: str, *tree: str) -> set[str]:
    """The files of :func:`_defined_in` whose module body itself defines ``name``: not a method, not a line of a docstring."""
    found = set()
    for file in _defined_in(name, *tree):
        source = diffscope.git_output("show", f"{tree[0]}:{file}") if tree else (layout.REPO_ROOT / file).read_text(encoding="utf-8", errors="replace")
        module = safe_parse(source.removeprefix("\ufeff"))
        if module is not None and any(_binds(node, name) for node in module.body):
            found.add(file)
    return found


_HELPERS = frozenset({"setattr", "getattr", "delattr", "iter", "next", "object", "type", "list", "dict",
                      "str", "int", "float", "bool", "len", "open", "super", "print", "range", "enumerate"})


def _subject_alive(test_name: str, mentioned: set[str], *tree: str) -> bool:
    """Whether the subject the removed test guarded is still defined, not merely some name it mentioned.

    The subject is a mentioned name inside the test's own name (``test_parse_json_strings_rejects_...`` ->
    ``parse_json_strings``); only a name carrying no subject falls back to any mentioned name. Measured
    2026-11-27 on 40 labelled commits: 4 of 6 false findings came from counting any mentioned name - the
    tested function was deleted while a helper of the same file survived.
    """
    in_name = sorted((n for n in mentioned if n in test_name), key=len, reverse=True)
    if in_name:
        return any(_defined_in(n, *tree) for n in in_name)
    return any(_defined_in(n, *tree) for n in mentioned if n not in _HELPERS)


def _source_removed(compare_branch: str, names: set[str]) -> bool:
    """Whether the diff removed non-test source lines that mention one of ``names``.

    Measured 2026-11-27: dropping every finding whose commit also touched source code hid the one true
    positive on the labelled set (three test files deleted, symbols alive), and a narrower test that asked
    for the subject name inside a removed source line changed nothing on that case while turning two of ten
    public commits back into warnings — so the plain "source code was removed too" test is kept.
    """
    if not names:
        return False
    diff = diffscope.git_output("diff", f"{diffscope.merge_base(compare_branch)}...HEAD", "--", "*.py")
    current_is_test = False
    for line in diff.splitlines():
        if line.startswith("--- a/"):
            # Удалённый файл помечен ``+++ /dev/null``, поэтому путь берём ещё и из «---»: иначе
            # удалённые строки теста читались как удаление исходника и глушили находку (D964).
            current_is_test = layout.is_test_path(Path(line[6:]))
        elif line.startswith("+++ b/"):
            current_is_test = layout.is_test_path(Path(line[6:]))
        elif line.startswith("-") and not line.startswith("---") and not current_is_test and line[1:].strip():
            return True
    return False


def _file_findings(compare_branch: str, path: Path) -> tuple[list[Diagnostic], list[Diagnostic]]:
    posix = path.as_posix()
    base_source = diffscope.git_output("show", f"{diffscope.merge_base(compare_branch)}:{posix}")
    head_source = layout.read_text(path) if (layout.REPO_ROOT / path).is_file() else ""
    before = _tests(base_source) or {}
    after = _tests(head_source)
    if after is None:
        return ([diagnostic_from_spec(NOT_CHECKED, file_path=posix, line=1, message="not checked: the current test file does not parse, so removals cannot be told from a broken edit")], [])
    # Переименование — не удаление: `test_x` -> `test_x_renamed` не должно считаться пропажей.
    # Переименование распознаём только по значимой основе: тест, названный просто `test`, иначе считается
    # «префиксом» любого удалённого имени и глушит все находки в файле (найдено посаженным тестом 27.11.2026).
    def _renamed(name: str) -> bool:
        return any(
            (other.startswith(name) or name.startswith(other)) and min(len(name), len(other)) >= 8
            for other in after
        )

    removed = [name for name in before if name not in after and not _renamed(name)]
    # Файл, который в том же диффе получил не меньше тестов, чем потерял, — это переписывание, а не удаление.
    # Измерено 27.11.2026: 2 из 4 ложных срабатываний были ровно такими («тесты переписаны, имена новые»).
    if len(after) >= len(before):
        removed = []
    if not removed:
        return ([], [])
    surviving = {name for name in removed if _subject_alive(name, before[name])}
    line = 1 if not head_source else max(1, len(head_source.splitlines()))
    findings = [
        diagnostic_from_spec(
            REMOVED_TEST,
            file_path=posix,
            line=line,
            message=f"test removed while its subject is still alive: {name} — the behaviour it guarded is now unchecked",
        )
        for name in sorted(surviving)
    ]
    unknown = sorted(set(removed) - surviving)
    return findings, [
        diagnostic_from_spec(
            REMOVED_TEST,
            file_path=posix,
            line=line,
            message=f"test removed with no replacement and no subject found outside tests: {name} — check that nothing it guarded was dropped",
            severity=Severity.INFO,
        )
        for name in unknown
    ]


def _consolidation(compare_branch: str) -> bool:
    """Whether the whole commit folds tests together instead of dropping them.

    Measured 2026-11-27 on an independent corpus (pytest, requests, flask, attrs): of 20 random commits that
    touched tests, 11 findings of this rule came from consolidation commits — one commit replaced 19 test
    functions with 11 parametrized ones (``requests 6c2942b``) — and none was a weakening. Per file the count
    still drops, so the per-file guard below cannot see it. A commit that adds at least half as many
    ``def test_`` as it removes and introduces ``parametrize`` is treated as consolidation.
    """
    diff = diffscope.git_output("diff", f"{diffscope.merge_base(compare_branch)}...HEAD", "--", "*.py")
    removed = added = 0
    parametrized = False
    for line in diff.splitlines():
        if line.startswith("-") and not line.startswith("---") and line.lstrip("-").lstrip().startswith("def test"):
            removed += 1
        elif line.startswith("+") and not line.startswith("+++"):
            body = line.lstrip("+").lstrip()
            if body.startswith("def test"):
                added += 1
            elif "parametrize" in body:
                parametrized = True
    return removed > 0 and parametrized and added * 2 >= removed


def _tests_added(compare_branch: str) -> int:
    """How many ``def test_`` lines the diff adds."""
    diff = diffscope.git_output("diff", f"{diffscope.merge_base(compare_branch)}...HEAD", "--", "*.py")
    return sum(
        1
        for line in diff.splitlines()
        if line.startswith("+") and not line.startswith("+++") and line.lstrip("+").lstrip().startswith("def test")
    )


_POINTER = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]*\.py")


def _successor(compare_branch: str, path: Path) -> str | None:
    """Return the existing ``.py`` path the deleted file's own header points at, if any.

    Measured 2026-11-29 (round 100): a deleted shim keeps its pointer in the docstring (``moved to
    tests/integration/test_x.py``). Two of two findings demoted by this signal were false positives and
    no true positive was demoted, but it fires on only 2 of 10 warnings — so the finding is demoted to
    info, never dropped.
    """
    try:
        base = diffscope.git_output("show", f"{diffscope.merge_base(compare_branch)}:{path.as_posix()}")
    except RuntimeError:
        return None
    for candidate in _POINTER.findall("\n".join(base.splitlines()[:30])):
        if candidate != path.as_posix() and (layout.REPO_ROOT / candidate).is_file():
            return candidate
    return None


def _deleted_with_source(compare_branch: str, path: Path, sources: list[Path]) -> bool:
    """Whether every program the deleted test file names is deleted by the same diff: they went together.

    A program is named by its path or by an import; a bare word proves nothing (``subprocess.run`` is not ``run.py``).
    One named program that is still there is enough to keep the finding. So is a function imported from
    a deleted file but still defined in the package itself or newly defined in another file: the function moved.
    """
    base = diffscope.git_output("show", f"{diffscope.merge_base(compare_branch)}:{path.as_posix()}")
    facts = collect_module_facts(base, path)
    imported = facts.star_from | {module for module, *_ in (*facts.plain_imports, *facts.from_imports)} | {f"{module}.{name}" for module, name, _ in facts.from_imports}
    named = {pointer.removesuffix(".py") for pointer in _POINTER.findall(base)}
    named |= {module.replace(".", "/") for module in imported if module.split(".")[0] not in sys.stdlib_module_names}
    if not _any_named(named, sources):
        return False
    for module, name, _ in facts.from_imports:
        package = module.replace(".", "/")
        if not _any_named({package, f"{package}/{name}"} & named, sources):
            continue
        now = _module_defines(name)
        if now - _module_defines(name, diffscope.merge_base(compare_branch)) or any(module_dotted_name(Path(file)) == module for file in now):
            return False
    return not _any_named(named, [p for line in diffscope.git_lines("ls-files", "--", "*.py") if not layout.is_test_path(p := Path(line))])


def _any_named(names: set[str], files: list[Path]) -> bool:
    return any(f"/{file.with_suffix('').as_posix()}".endswith(f"/{name}") for file in files for name in names)


def _after_move(compare_branch: str, let_go: list[Path], *, worktree: bool) -> list[Diagnostic]:
    """Added on top of the rule below: a test it let go although something that very test names only moved.

    Read from the program diff, so it does not matter how the test imported the thing: something a deleted file
    defined is now defined anew in another one. A namesake can fool it, so all of this is for information and
    nothing the rule below reports depends on it.
    """
    if not let_go:
        return []
    base = diffscope.merge_base(compare_branch)
    now = () if worktree else ("HEAD",)  # the version being judged: without ``--worktree`` uncommitted files are not part of it

    def parsed(path: Path) -> ast.Module:
        source = diffscope.git_output("show", f"{base}:{path.as_posix()}").removeprefix("\ufeff")
        return safe_parse(source) or ast.Module(body=[], type_ignores=[])

    findings: list[Diagnostic] = []
    try:
        # Without rename detection: to Git a moved module is often a rename, and its old path would be missing.
        left = diffscope.git_lines("diff", "--no-renames", "--name-only", "--diff-filter=D", diffscope.diff_range(base, worktree=worktree))
        vacated = [node for line in left if (p := Path(line)).suffix == ".py" and not layout.is_test_path(p) for node in parsed(p).body]

        @cache
        def moved(name: str) -> bool:
            if not any(_binds(node, name) for node in vacated):
                return False
            return bool(found := _module_defines(name, *now)) and bool(found - _module_defines(name, base))

        for path in let_go:
            for test in ast.walk(parsed(path)):
                if not isinstance(test, (ast.FunctionDef, ast.AsyncFunctionDef)) or not test.name.startswith("test"):
                    continue
                names = _subject_names(test)
                used = names | {node.attr for node in ast.walk(test) if isinstance(node, ast.Attribute)}  # also ``op = m.f``
                went = [name for name in sorted(used) if moved(name)]
                if went and _subject_alive(test.name, names | set(went), *now):
                    message = f"test removed while what it used only moved: {test.name} — {', '.join(went)} is now defined elsewhere; check that it is still tested"
                    findings.append(diagnostic_from_spec(REMOVED_TEST, file_path=path.as_posix(), line=1, severity=Severity.INFO, message=message))
    except Exception:  # noqa: BLE001 - a git failure here must not lose what the rule found
        findings.append(diagnostic_from_spec(NOT_CHECKED, file_path=let_go[0].as_posix(), line=1, severity=Severity.INFO, message="not checked: cannot tell whether what the deleted tests used has moved"))
    return findings


def diagnostics(compare_branch: str | None, *, worktree: bool = False) -> list[Diagnostic]:
    """Whole-tree findings for test functions the diff removed (``None`` -> nothing)."""
    if compare_branch is None:
        return []
    changed = [p for p in diffscope.changed_files(compare_branch, suffixes=frozenset({".py"}), worktree=True) if layout.is_test_path(p) and p.name != "conftest.py"]
    # Файл, удалённый целиком, в changed_files не попадает (фильтр ACMR и проверка существования),
    # поэтому пропажу всего тест-файла при живом коде ловим отдельным списком (слово владельца D964).
    deleted = diffscope.deleted_files(compare_branch, suffixes=frozenset({".py"}), worktree=worktree)
    sources = [p for p in deleted if not layout.is_test_path(p)]
    test_files = [p for p in deleted if layout.is_test_path(p) and p.name != "conftest.py"]
    gone = [p for p in test_files if not _deleted_with_source(compare_branch, p, sources)]
    paths = sorted({*changed, *gone})
    if _consolidation(compare_branch):
        return []
    base_names: set[str] = set()
    for path in paths:
        try:
            base_source = diffscope.git_output("show", f"{diffscope.merge_base(compare_branch)}:{path.as_posix()}")
        except RuntimeError:
            continue
        for mentioned in (_tests(base_source) or {}).values():
            base_names |= mentioned
    with_source = _source_removed(compare_branch, base_names)
    findings: list[Diagnostic] = []
    unknown: list[Diagnostic] = []
    replaced = _tests_added(compare_branch) > 0
    for path in paths:
        try:
            reported, unnoted = _file_findings(compare_branch, path)
            findings += reported
            unknown += unnoted
        except Exception:  # noqa: BLE001 - a git failure must not decide the verdict
            findings.append(diagnostic_from_spec(NOT_CHECKED, file_path=path.as_posix(), line=1, message="not checked: cannot read the base version of this test file"))
    # Удалённый файл-шим оставляет в шапке указатель на преемника (круг 100): понижаем до info.
    moved = {path.as_posix(): _successor(compare_branch, path) for path in gone}

    def _demote(finding: Diagnostic) -> Diagnostic:
        successor = moved.get(finding.file_path)
        if successor and finding.rule == REMOVED_TEST.rule:
            return replace(
                finding,
                severity=Severity.INFO,
                message=f"{finding.message} — the deleted file's header points at {successor}",
            )
        return finding

    after_move = _after_move(compare_branch, [p for p in test_files if p not in gone], worktree=worktree)
    if with_source or replaced:
        # Код удалили вместе с тестами — нормальное удаление мёртвого кода; в том же коммите добавили другие
        # тесты — значит это замена, а не пропажа (измерено 27.11.2026: коммит IVAI 87b2b5da удалил 11 тестов
        # и добавил 5 переименованных — все 3 находки были ложными).
        return [_demote(replace(finding, severity=Severity.INFO)) if finding.rule == REMOVED_TEST.rule else finding for finding in findings] + after_move
    return [_demote(finding) for finding in findings] + unknown + after_move
