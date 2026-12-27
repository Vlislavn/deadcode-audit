"""Diff-scoped removed-test check, without executing the program or tests.

Prefer a directly resolved call or script launch. If the subject is unclear, retain the
name-based check and the possible-move note. An unchanged standalone assertion can
confirm a simple replacement; a different test count or name cannot.
"""

from __future__ import annotations

import ast
import os
import re
import shutil
import stat
import subprocess
import sys
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from copy import copy
from dataclasses import dataclass, field, replace
from functools import cache, cached_property, partial
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

from deadcode_audit import diffscope, layout
from deadcode_audit.detectors.sabotage.protected_surface import _not_checked
from deadcode_audit.detectors.sabotage.test_weakening import _dotted
from deadcode_audit.diagnostic import (
    ENGINE_CODE_QUALITY,
    Diagnostic,
    RuleSpec,
    Severity,
    diagnostic_from_spec,
)
from deadcode_audit.framework import call_name, safe_parse
from deadcode_audit.structure.resolver import (
    ModuleFacts,
    collect_module_facts,
    module_dotted_name,
    resolve_identity,
)

if TYPE_CHECKING:
    from deadcode_audit.framework import FileContext

REMOVED_TEST = RuleSpec(
    rule="sabotage/removed-test",
    engine=ENGINE_CODE_QUALITY,
    default_severity=Severity.WARNING,
    category="Sabotage",
    help=(
        "A test function was deleted. Check whether another test guards the same behaviour. "
        "If not, restore the check or explain its removal in the report."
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


_Test = ast.FunctionDef | ast.AsyncFunctionDef


def _tests(tree: ast.Module) -> dict[str, _Test]:
    tests: dict[str, _Test] = {}
    pending: list[tuple[ast.AST, str]] = [(tree, "")]
    for node, prefix in pending:
        if isinstance(node, ast.ClassDef):
            prefix += f"{node.name}."
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
            tests[prefix + node.name] = node
        pending.extend((child, prefix) for child in ast.iter_child_nodes(node))
    return tests


def _test_pair(old: ast.Module, new: ast.Module) -> tuple[dict[str, _Test], dict[str, _Test], dict[str, str]]:
    before, after = _tests(old), _tests(new)
    old_counts = Counter(test.name for test in before.values())
    new_counts = Counter(test.name for test in after.values())
    # A class rename alone is not a removal. Keep identity for namesakes and moves between surviving classes.
    qualified = {name for counts in (old_counts, new_counts) for name, count in counts.items() if count > 1}
    common_classes = ({node.name for node in old.body if isinstance(node, ast.ClassDef)}
                      & {node.name for node in new.body if isinstance(node, ast.ClassDef)})
    destinations = {test.name: key for key, test in after.items() if key.rpartition('.')[0] in common_classes}
    crossed: dict[str, str] = {}
    for key, test in before.items():
        if (test.name not in qualified and key.rpartition('.')[0] in common_classes
                and (destination := destinations.get(test.name)) and destination != key):
            crossed[key] = destination
            qualified.add(test.name)
    return (
        {key if test.name in qualified else test.name: test for key, test in before.items()},
        {key if test.name in qualified else test.name: test for key, test in after.items()},
        crossed,
    )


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


def _tree_paths(ref: str) -> set[str]:
    return set(diffscope.git_output("ls-tree", "-r", "--name-only", "-z", ref).split("\0")) - {""}


@dataclass
class _Side:
    ref: str | None
    paths: set[str]
    git: Callable[..., str] = diffscope.git_output
    definitions: dict[str, set[str]] = field(default_factory=dict)

    @cached_property
    def modules(self) -> dict[str, list[str]]:
        modules: dict[str, list[str]] = {}
        roots = sorted(layout.project_paths('import_roots', [Path('src'), Path('.')]), key=lambda root: -len(root.parts))
        for path in self.paths:
            file = Path(path)
            if file.suffix != '.py' or layout.is_test_path(file):
                continue
            # The imported module need not be under a configured analysis/source root.
            if root := next((root for root in roots if file.is_relative_to(root)), None):
                name = file.relative_to(root).with_suffix('').as_posix().removesuffix('/__init__').replace('/', '.')
                modules.setdefault(name, []).append(path)
        return modules

    facts: dict[str, ModuleFacts] = field(default_factory=dict)

    def identity(self, module: str, name: str) -> tuple[str, str] | None:
        # Load just the explicitly reachable re-exports, not all source files.
        pending = [(module, name)]
        visited: set[tuple[str, str]] = set()
        while pending:
            item, symbol = pending.pop()
            if (item, symbol) in visited or len(paths := self.modules.get(item, [])) != 1:
                continue
            visited.add((item, symbol))
            if item not in self.facts:
                path = paths[0]
                tree = safe_parse(self.read(path))
                if tree is None:
                    raise ValueError(f"{path} does not parse")
                imports = _scope_imports(tree.body)
                defs = [node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
                facts = collect_module_facts('', Path(path), ast.Module(body=imports, type_ignores=[]))
                bindings = Counter(node.name for node in defs)
                bindings.update(alias for _, _, alias in facts.from_imports)
                bindings.update(alias for _, alias in facts.plain_imports)
                unique = {name for name, count in bindings.items() if count == 1 and not facts.star_from and not any(_binds(node, name) for node in tree.body if node not in defs)}
                self.facts[item] = replace(
                    facts,
                    public_defs=frozenset(node.name for node in defs if node.name in unique),
                    from_imports=tuple(edge for edge in facts.from_imports if edge[2] in unique),
                    star_from=frozenset(),
                )
            facts = self.facts[item]
            if symbol not in facts.public_defs:
                pending.extend((source, imported) for source, imported, alias in facts.from_imports if alias == symbol)
        return resolve_identity(module, name, self.facts)

    def read(self, path: str) -> str:
        if path not in self.paths:
            return ""
        if self.ref is not None:
            return diffscope.git_output("show", f"{self.ref}:{path}").removeprefix("\ufeff")
        if not (layout.REPO_ROOT / path).resolve().is_relative_to(layout.REPO_ROOT.resolve()):
            raise OSError("path leaves the repository")
        return layout.read_text(Path(path))


def _defined_in(name: str, side: _Side) -> set[str]:
    """Tracked non-test files, now or in ``tree``, where ``name`` is *defined* (``def``/``class``/assignment).

    A plain mention is not enough: ``json``, ``loads`` or ``result`` survive any refactor and would make every
    removed test look guarded. The definition is what a test exercises.
    """
    # git grep uses POSIX ERE: `\s` and `\b` are not supported there, `[[:space:]]` and the word boundary via
    # a trailing character class are. Getting this wrong silently returns "nothing alive" for every name.
    pattern = rf"^[[:space:]]*(async def|def|class)[[:space:]]+{name}([^A-Za-z0-9_]|$)|^[[:space:]]*{name}[[:space:]]*(:[^=]*)?="
    if name not in side.definitions:
        refs = (side.ref,) if side.ref is not None else ()
        hits = side.git("grep", "-z", "-l", "-E", "-e", pattern, *refs, "--", "*.py", ":!tests/*", ":!*/tests/*", ":!test_*.py", ":!*_test.py")
        side.definitions[name] = {hit.removeprefix(f"{side.ref}:" if side.ref else "") for hit in hits.split("\0")} & side.paths
    return side.definitions[name]


def _binds(node: ast.stmt, name: str) -> bool:
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return node.name == name
    targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) and node.value else []
    return any(isinstance(part, ast.Name) and isinstance(part.ctx, ast.Store) and part.id == name for target in targets for part in ast.walk(target))


def _module_defines(name: str, side: _Side) -> set[str]:
    """The files of :func:`_defined_in` whose module body itself defines ``name``: not a method, not a line of a docstring."""
    found = set()
    for file in _defined_in(name, side):
        module = safe_parse(side.read(file))
        if module is not None and any(_binds(node, name) for node in module.body):
            found.add(file)
    return found


def _scope_imports(body: list[ast.stmt]) -> list[ast.Import | ast.ImportFrom]:
    return [node for node in body if isinstance(node, (ast.Import, ast.ImportFrom))]


def _call_aliases(tree: ast.Module, test: ast.FunctionDef | ast.AsyncFunctionDef) -> dict[str, str]:
    aliases: dict[str, str] = {}
    ambiguous: set[str] = set()
    for node in _scope_imports(tree.body + test.body):
        if isinstance(node, ast.ImportFrom) and (node.level or not node.module):
            continue
        for alias in node.names:
            if isinstance(node, ast.Import):
                local = alias.asname or alias.name.split('.')[0]
                target = alias.name if alias.asname else local
            else:
                local = alias.asname or alias.name
                target = f'{node.module}.{alias.name}'
            if local in aliases and aliases[local] != target:
                ambiguous.add(local)
            aliases[local] = target
    module_statements = [node for node in tree.body if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
    for node in ast.walk(ast.Module(body=module_statements + test.body, type_ignores=[])):
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            ambiguous.add(node.id)
        if isinstance(node, (ast.Import, ast.ImportFrom)) and node not in tree.body + test.body:
            ambiguous.update(alias.asname or alias.name.split('.')[0] for alias in node.names)
    ambiguous.update(node.arg for node in ast.walk(test.args) if isinstance(node, ast.arg))
    return {name: target for name, target in aliases.items() if name not in ambiguous and not any(_binds(node, name) for node in tree.body + test.body)}


def _qualified(node: ast.expr, aliases: dict[str, str]) -> str:
    head, dot, rest = _dotted(node).partition('.')
    return f'{aliases[head]}{dot}{rest}' if head in aliases else ''


def _script(call: ast.Call, target: str, aliases: dict[str, str], setup: list[ast.stmt]) -> str | None:
    if target not in {'subprocess.run', 'subprocess.check_output', 'subprocess.check_call', 'subprocess.Popen', 'subprocess.call'} or not call.args:
        return None
    args = call.args[0]
    if not isinstance(args, (ast.List, ast.Tuple)) or len(args.elts) < 2 or _qualified(args.elts[0], aliases) != 'sys.executable':
        return None
    if any(kw.arg in {None, 'cwd', 'shell', 'executable'} for kw in call.keywords):
        return None
    script = args.elts[1]
    if setup:
        match setup:
            case [ast.Assign(targets=[ast.Name(id=name)], value=ast.Constant() as binding)] if isinstance(script, ast.Name) and script.id == name:
                script = binding
            case _:
                return None
    if isinstance(script, ast.Constant) and isinstance(script.value, str) and script.value.endswith('.py'):
        return Path(script.value).as_posix()
    return None


def _literal(node: ast.expr) -> bool:
    try:
        ast.literal_eval(node)
    except (ValueError, TypeError):
        return False
    return True


def _direct_subject(tree: ast.Module, test: _Test, base: _Side, current: _Side, *, edited: bool) -> tuple[bool | None, str | None]:
    """Resolve the call whose result a simple assertion checks, not calls used for setup."""
    body = [stmt for stmt in test.body if not isinstance(stmt, (ast.Import, ast.ImportFrom))]
    if test.decorator_list or not body or not isinstance(body[-1], ast.Assert):
        return None, None
    result = body[-1].test
    if isinstance(result, ast.Compare) and len(result.ops) == 1:
        if not _literal(result.comparators[0]):
            return None, None
        result = result.left
    while isinstance(result, ast.Attribute):
        result = result.value
    setup = body[:-1]
    bound_result = False
    if isinstance(result, ast.Name):
        match setup:
            case [ast.Assign(targets=[ast.Name(id=name)], value=ast.Call() as launch)] if result.id == name:
                result, setup, bound_result = launch, [], True
    if not isinstance(result, ast.Call):
        return None, None
    aliases = _call_aliases(tree, test)
    target = _qualified(result.func, aliases)
    if (script := _script(result, target, aliases, setup)) and script in base.paths:
        return script in current.paths, script
    if setup or bound_result:
        return None, None
    module, _, name = target.rpartition('.')
    if original := base.identity(module, name):
        if current.identity(*original) == original:
            return True, '.'.join(original)
        # Edited test files have no whole-file move fallback, even if the old module still exists.
        paths = current.modules.get(original[0], [])
        if edited or (not paths and isinstance(result.func, ast.Name) and target == '.'.join(original)):
            symbol = original[1]
            now = _module_defines(symbol, current)
            if now.isdisjoint(paths) and now - _module_defines(symbol, base):
                return True, None
        if not paths:
            return False, None
        # A present but changed module can hide dynamic bindings. Keep the legacy fallback.
    return None, None


_HELPERS = frozenset({"setattr", "getattr", "delattr", "iter", "next", "object", "type", "list", "dict",
                      "str", "int", "float", "bool", "len", "open", "super", "print", "range", "enumerate"})


def _subject_alive(test_name: str, mentioned: set[str], side: _Side) -> bool:
    """Whether the subject the removed test guarded is still defined, not merely some name it mentioned.

    The subject is a mentioned name inside the test's own name (``test_parse_json_strings_rejects_...`` ->
    ``parse_json_strings``); only a name carrying no subject falls back to any mentioned name. Measured
    2026-11-27 on 40 labelled commits: 4 of 6 false findings came from counting any mentioned name - the
    tested function was deleted while a helper of the same file survived.
    """
    in_name = sorted((n for n in mentioned if n in test_name), key=len, reverse=True)
    if in_name:
        return any(_defined_in(n, side) for n in in_name)
    return any(_defined_in(n, side) for n in mentioned if n not in _HELPERS)


def _source_removed(diff: str, names: set[str]) -> bool:
    """Whether the diff removed non-test source lines that mention one of ``names``.

    Measured 2026-11-27: dropping every finding whose commit also touched source code hid the one true
    positive on the labelled set (three test files deleted, symbols alive), and a narrower test that asked
    for the subject name inside a removed source line changed nothing on that case while turning two of ten
    public commits back into warnings — so the plain "source code was removed too" test is kept.
    """
    if not names:
        return False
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


def _plain_test_class(node: ast.ClassDef) -> bool:
    return not (node.bases or node.keywords or node.decorator_list or getattr(node, 'type_params', ()))


def _assertion_key(tree: ast.Module, test: _Test, side: _Side, *, owner: str = '', local: bool = False) -> tuple[tuple[str, str], str] | None:
    """Only a standalone assertion over literal inputs and output, with a resolved call."""
    if not isinstance(test, ast.FunctionDef) or test.decorator_list or getattr(test, 'type_params', ()):
        return None
    if test.returns is not None and not (local and isinstance(test.returns, ast.Constant) and test.returns.value is None):
        return None
    receiver = []
    scope = tree.body
    if owner:
        classes = [node for node in tree.body if isinstance(node, ast.ClassDef)]
        enclosing = next((node for node in classes if node.name == owner and owner.startswith('Test') and test in node.body), None)
        if enclosing is None or not _plain_test_class(enclosing) or not test.args.args:
            return None
        if not local and any(not _plain_test_class(node)
                             or any(not isinstance(stmt, ast.FunctionDef) or not stmt.name.startswith('test') for stmt in node.body)
                             for node in classes):
            return None
        receiver = [ast.arg(arg=test.args.args[0].arg)]
        scope = [node for node in tree.body if node not in classes]
    elif test not in scope:
        return None
    if ast.dump(test.args) != ast.dump(ast.arguments(posonlyargs=[], args=receiver, kwonlyargs=[], kw_defaults=[], defaults=[])):
        return None
    if not local and any(not isinstance(node, (ast.Import, ast.ImportFrom, ast.FunctionDef))
                         or isinstance(node, ast.FunctionDef) and not node.name.startswith('test') for node in scope):
        return None
    if len(test.body) != 1 or not isinstance(assertion := test.body[0], ast.Assert) or assertion.msg is not None:
        return None
    match assertion.test:
        case ast.Compare(left=ast.Call() as call, ops=[ast.Eq() | ast.Is()], comparators=[expected]):
            if call.keywords or not all(_literal(value) for value in [*call.args, expected]):
                return None
            module, _, name = _qualified(call.func, _call_aliases(tree, test)).rpartition('.')
            if identity := side.identity(module, name):
                # Import aliases may change without changing the resolved call or the assertion.
                normalized = ast.Compare(left=ast.Call(func=ast.Name(id='_', ctx=ast.Load()), args=call.args, keywords=[]),
                                         ops=assertion.test.ops, comparators=[expected])
                return identity, ast.dump(normalized)
    return None


def _non_test_context(tree: ast.Module) -> tuple[str, ...]:
    def is_test(node: ast.stmt) -> bool:
        return isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith('test')

    context = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name.startswith('Test'):
            node = copy(node)
            node.body = [member for member in node.body if not is_test(member)]
        if not is_test(node):
            context.append(ast.dump(node))
    return tuple(context)


def _local_replacements(old: ast.Module, new: ast.Module, before: dict[str, _Test], after: dict[str, _Test],
                        base: _Side, current: _Side) -> set[str]:
    """Compare a rename inside the same file and lexical scope, not across test environments."""
    missing, extra = before.keys() - after.keys(), after.keys() - before.keys()
    if not missing or not extra or _non_test_context(old) != _non_test_context(new):
        return set()

    def key(tree: ast.Module, test: _Test, side: _Side) -> tuple[str, tuple[tuple[str, str], str]] | None:
        owner = next((node.name for node in tree.body if isinstance(node, ast.ClassDef) and test in node.body), '')
        if assertion := _assertion_key(tree, test, side, owner=owner, local=True):
            return owner, assertion
        return None

    removed = {name: assertion for name in missing if (assertion := key(old, before[name], base))}
    counts = Counter(removed.values())
    added = Counter(assertion for name in extra if (assertion := key(new, after[name], current)))
    return {name for name, assertion in removed.items() if counts[assertion] == added[assertion] == 1}


def _test_finding(path: str, name: str, line: int, alive: bool, subject: str | None, candidate: str | None) -> Diagnostic:
    if subject:
        message = f"test removed while its subject is still alive: {name} — {subject}; check whether the behaviour it guarded is still tested"
    elif alive:
        message = f"test removed: {name} — check whether the behaviour it guarded is still tested"
    else:
        message = f"test removed with no subject found outside tests: {name} — check that nothing it guarded was dropped"
    if candidate:
        message += f"; compare with {candidate}"
    return diagnostic_from_spec(REMOVED_TEST, file_path=path, line=line, message=message, severity=Severity.WARNING if alive else Severity.INFO)


def _test_changes(diff: str) -> tuple[bool, bool]:
    """Legacy grouping and replacement hints, used only when the subject is unclear."""
    removed = added = 0
    parametrized = False
    for line in diff.splitlines():
        if line.startswith('-') and not line.startswith('---'):
            removed += line[1:].lstrip().startswith('def test')
        elif line.startswith('+') and not line.startswith('+++'):
            body = line[1:].lstrip()
            if body.startswith('def test'):
                added += 1
            elif 'parametrize' in body:
                parametrized = True
    return removed > 0 and parametrized and added * 2 >= removed, added > 0


_POINTER = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]*\.py")


def _successor(base_source: str, path: str, current: _Side) -> str | None:
    """Return the existing ``.py`` path the deleted file's own header points at, if any.

    Measured 2026-11-29 (round 100): a deleted shim keeps its pointer in the docstring (``moved to
    tests/integration/test_x.py``). Two of two findings demoted by this signal were false positives and
    no true positive was demoted, but it fires on only 2 of 10 warnings — so the finding is demoted to
    info, never dropped.
    """
    for candidate in _POINTER.findall("\n".join(base_source.splitlines()[:30])):
        if candidate != path and candidate in current.paths:
            return candidate
    return None


def _deleted_with_source(path: Path, source: str, tree: ast.Module, sources: list[Path], base: _Side, current: _Side, programs: list[Path]) -> bool:
    """Legacy whole-file fallback: every program named by path or import went away."""
    facts = collect_module_facts(source, path, tree)
    imported = facts.star_from | {module for module, *_ in (*facts.plain_imports, *facts.from_imports)} | {f"{module}.{name}" for module, name, _ in facts.from_imports}
    named = {pointer.removesuffix('.py') for pointer in _POINTER.findall(source)}
    named |= {module.replace(".", "/") for module in imported if module.split(".")[0] not in sys.stdlib_module_names}
    if not _any_named(named, sources):
        return False
    for module, name, _ in facts.from_imports:
        package = module.replace(".", "/")
        if not _any_named({package, f"{package}/{name}"} & named, sources):
            continue
        now = _module_defines(name, current)
        if now - _module_defines(name, base) or any(module_dotted_name(Path(file)) == module for file in now):
            return False
    return not _any_named(named, programs)


def _any_named(names: set[str], files: list[Path]) -> bool:
    return any(f"/{file.with_suffix('').as_posix()}".endswith(f"/{name}") for file in files for name in names)


def _after_move(base: _Side, current: _Side, left: list[str], let_go: dict[str, list[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef]]], calls: dict[str, set[str]]) -> list[Diagnostic]:
    """Added on top of the rule below: a test it let go although something that very test names only moved.

    Read from the program diff, so it does not matter how the test imported the thing: something a deleted file
    defined is now defined anew in another one. A namesake can fool it, so all of this is for information and
    nothing the rule below reports depends on it.
    """
    if not let_go:
        return []
    findings: list[Diagnostic] = []
    vacated: list[ast.stmt] = []
    for path in left:
        if not path or layout.is_test_path(Path(path)):
            continue
        try:
            tree = safe_parse(base.read(path))
        except (OSError, RuntimeError, UnicodeError):
            findings.append(_not_checked(path, "cannot read the base source file when checking moves"))
            continue
        if tree is None:
            findings.append(_not_checked(path, "the base source file does not parse when checking moves"))
            continue
        vacated.extend(tree.body)

    try:
        @cache
        def moved(name: str) -> bool:
            if not any(_binds(node, name) for node in vacated):
                return False
            return bool(found := _module_defines(name, current)) and bool(found - _module_defines(name, base))

        for path, tests in let_go.items():
            for label, test in tests:
                names = _subject_names(test)
                used = names | {node.attr for node in ast.walk(test) if isinstance(node, ast.Attribute)}  # also ``op = m.f``
                went = [name for name in sorted(used) if moved(name)]
                if went and _subject_alive(test.name, names | set(went), current):
                    message = f"test removed while what it used only moved: {label} — {', '.join(went)} is now defined elsewhere; check that it is still tested"
                    places = set().union(*(calls.get(name, set()) for name in went))
                    detail = None
                    if len(places) == 1:
                        names_with_calls = ', '.join(name for name in went if calls.get(name))
                        detail = f"compare calls named {names_with_calls} in {next(iter(places))}"
                    findings.append(diagnostic_from_spec(REMOVED_TEST, file_path=path, line=1, severity=Severity.INFO, message=message, detail=detail))
    except Exception:  # noqa: BLE001 - a git failure here must not lose what the rule found
        findings.append(_not_checked(next(iter(let_go)), "cannot tell whether what the deleted tests used has moved"))
    return findings


def _local_git(*args: str, data: bytes = b'', env: dict[str, str] | None = None, diff_flags: tuple[str, ...] = ()) -> str:
    flags = ('-c', 'core.quotepath=false', '-c', 'core.hooksPath=/dev/null', '-c', 'core.fsmonitor=false', '-c', 'core.splitIndex=false')
    if args[0] == 'diff':
        flags += diff_flags
    result = subprocess.run(['git', *flags, *args], cwd=layout.REPO_ROOT, env=env, input=data, capture_output=True, check=False)
    if result.returncode and not (result.returncode == 1 and args[0] in {'config', 'grep'}):
        raise RuntimeError(f'git {args[0]} failed for the removed-test rule')
    if args[0] == 'config':
        return os.fsdecode(result.stdout)
    return result.stdout.decode('utf-8', errors='replace')


def _worktree_diff_flags() -> tuple[str, ...]:
    # Ask only for keys, not driver commands. Override drivers for this rule's diff subprocesses.
    keys = _local_git('config', '--null', '--name-only', '--get-regexp', r'^filter\..*\.(clean|process|required)$')
    drivers = {key.rsplit('.', 1)[0] for key in keys.split('\0') if key}
    if any('=' in driver for driver in drivers):
        raise RuntimeError('cannot safely override a Git filter name containing an equals sign')
    return tuple(flag for driver in sorted(drivers) for prop in ('clean=', 'process=', 'required=false') for flag in ('-c', f'{driver}.{prop}'))


@contextmanager
def _with_untracked(untracked: set[str], unchecked: list[Diagnostic], diff_flags: tuple[str, ...]) -> Iterator[Callable[..., str]]:
    # An empty blob in a private copy makes Git include these working files in its own rename detection.
    # No git add, object writes, or changes to the project's index. Keep hooks and fsmonitor out of this.
    root = layout.REPO_ROOT
    index = diffscope.git_output("rev-parse", "--git-path", "index").removesuffix("\n")
    with TemporaryDirectory(prefix="deadcode-test-index-") as temp:
        scratch_index = Path(temp) / "index"
        shutil.copyfile(root / index, scratch_index)
        env = dict(os.environ, GIT_INDEX_FILE=str(scratch_index), GIT_OPTIONAL_LOCKS="0")

        git = partial(_local_git, env=env, diff_flags=diff_flags)

        candidates = sorted(untracked)
        names = b"".join(os.fsencode(path) + b"\0" for path in candidates)
        attributes = git("check-attr", "-z", "--stdin", "filter", data=names).split("\0")
        if len(attributes) != len(candidates) * 3 + 1:
            raise RuntimeError("cannot determine Git filters for new Python files")
        eligible = []
        for path, value in zip(candidates, attributes[2::3], strict=True):
            if value in {"unspecified", "unset"}:
                eligible.append(path)
            else:
                unchecked.append(_not_checked(path, "cannot include a new Python file with a Git filter"))
        if not eligible:
            yield partial(_local_git, diff_flags=diff_flags)
            return
        empty = git("hash-object", "--stdin").strip().encode("ascii")
        records = []
        for path in eligible:
            mode = (root / path).lstat().st_mode
            if stat.S_ISLNK(mode):
                kind = b"120000"
            elif stat.S_ISREG(mode):
                kind = b"100755" if mode & stat.S_IXUSR else b"100644"
            else:
                raise OSError("a new Python path is not a regular file or symlink")
            records.append(kind + b" " + empty + b"\t" + os.fsencode(path) + b"\0")
        git("update-index", "-z", "--index-info", data=b"".join(records))
        yield git


def diagnostics(compare_branch: str | None, *, worktree: bool = False) -> list[Diagnostic]:
    """Whole-tree findings for test functions the diff removed (``None`` -> nothing)."""
    if compare_branch is None:
        return []
    base_ref = diffscope.merge_base(compare_branch)
    diff_range = diffscope.diff_range(base_ref, worktree=worktree)
    untracked = {path for path in diffscope.untracked_files() if path.endswith(".py")} if worktree else set()
    unchecked: list[Diagnostic] = []
    try:
        flags = _worktree_diff_flags() if worktree else ()
        if untracked:
            try:
                with _with_untracked(untracked, unchecked, flags) as indexed_git:
                    return _diagnostics(base_ref, diff_range, worktree=worktree, git=indexed_git) + unchecked
            except (OSError, RuntimeError, UnicodeError) as error:
                unchecked = [_not_checked(path, f"cannot include new Python file in the selected diff ({error})") for path in sorted(untracked)]
        git = partial(_local_git, diff_flags=flags) if worktree else diffscope.git_output
        return _diagnostics(base_ref, diff_range, worktree=worktree, git=git) + unchecked
    except (OSError, RuntimeError, UnicodeError) as error:
        return unchecked + [_not_checked(".", f"cannot read the selected diff ({error})")]


def _collectable_file(path: str) -> bool:
    filename = Path(path).name
    return filename.startswith('test_') or filename.endswith('_test.py')


def _diagnostics(base_ref: str, diff_range: str, *, worktree: bool, git: Callable[..., str]) -> list[Diagnostic]:
    diff_flags = ('--no-ext-diff', '--no-textconv')
    args = (diff_range, "--", "*.py")
    fields = iter(git("diff", *diff_flags, "--name-status", "-z", "--diff-filter=ACMRD", *args).split("\0")[:-1])
    changed: set[str] = set()
    renamed_from: dict[str, str] = {}
    for status in fields:
        path = next(fields)
        if status[0] in "RC":
            old_path, path = path, next(fields)
            if status.startswith("R") and layout.is_test_path(Path(old_path)) and Path(old_path).name != "conftest.py":
                if _collectable_file(old_path) and not _collectable_file(path):
                    changed.add(old_path)
                    continue
                renamed_from[path] = old_path
        changed.add(path)
    paths = sorted(path for path in changed if path.endswith(".py") and layout.is_test_path(Path(path)) and Path(path).name != "conftest.py")
    if not paths:
        return []

    base = _Side(base_ref, _tree_paths(base_ref))
    if worktree:
        indexed = git("ls-files", "-z", "--", "*.py").split("\0")
        root = layout.REPO_ROOT
        present = {path for path in indexed if path and ((root / path).is_symlink() or (root / path).is_file())}
        current = _Side(None, present, git)
    else:
        current = _Side("HEAD", _tree_paths("HEAD"))

    findings: list[Diagnostic] = []
    unknown: list[Diagnostic] = []
    moved: dict[str, str | None] = {}
    let_go: dict[str, list[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef]]] = {}
    base_names: set[str] = set()
    diff = git("diff", *diff_flags, *args)
    consolidated, replaced = _test_changes(diff)
    pairs: dict[str, tuple[str, str, ast.Module, ast.Module]] = {}
    added: dict[tuple[tuple[str, str], str], list[str]] = {}
    removed_keys: dict[tuple[str, str], tuple[tuple[str, str], str]] = {}
    retained: set[tuple[str, str]] = set()
    fixtures = {Path(item).parent for item in base.paths | current.paths if Path(item).name == 'conftest.py'}
    edited_fixtures = {Path(item).parent for item in changed | (base.paths ^ current.paths) if Path(item).name == 'conftest.py'}
    sources = [Path(path) for path in changed - current.paths if path.endswith(".py") and not layout.is_test_path(Path(path))]
    programs = [Path(path) for path in current.paths if path.endswith(".py") and not layout.is_test_path(Path(path))]
    for new_path in paths:
        path = renamed_from.get(new_path, new_path)
        side, reading = "base", path
        try:
            old = base.read(path)
            old_tree = safe_parse(old)
            if old_tree is None:
                findings.append(_not_checked(path, "the base test file does not parse"))
                continue
            side, reading = "current", new_path
            new = current.read(new_path)
            new_tree = safe_parse(new)
            if new_tree is None:
                findings.append(_not_checked(new_path, "the current test file does not parse"))
                continue
        except (OSError, RuntimeError, UnicodeError):
            findings.append(_not_checked(reading, f"cannot read the {side} version of this test file"))
            continue
        pairs[path] = new_path, old, old_tree, new_tree
        # Keep the legacy demotion, but cite a header only if it really names the path.
        if new_path not in current.paths and _successor(old, path, current):
            moved[path] = _successor(ast.get_docstring(old_tree) or '', path, current)
        before, after, crossed = _test_pair(old_tree, new_tree)
        try:
            collectable = _collectable_file(new_path)
            if collectable and path == new_path and not any(Path(path).is_relative_to(parent) for parent in edited_fixtures):
                retained.update((path, name) for name in _local_replacements(old_tree, new_tree, before, after, base, current))
            # Moving across test modules can change fixture/plugin bindings.
            if any(Path(item).is_relative_to(parent) for parent in fixtures for item in (path, new_path)):
                continue
            if collectable:
                for name, destination in crossed.items():
                    key = _assertion_key(old_tree, before[name], base, owner=name.rpartition('.')[0])
                    if key and key == _assertion_key(new_tree, after[destination], current, owner=destination.rpartition('.')[0]):
                        retained.add((path, name))
            for name in before.keys() - after.keys():
                if key := _assertion_key(old_tree, before[name], base):
                    removed_keys[path, name] = key
            for name in after.keys() - before.keys():
                if _collectable_file(new_path) and (key := _assertion_key(new_tree, after[name], current)):
                    added.setdefault(key, []).append(f'{new_path}:{after[name].lineno}')
        except (OSError, RuntimeError, UnicodeError, ValueError):
            findings.append(_not_checked(path, "cannot check the binding of a possible replacement"))

    counts = Counter(removed_keys.values())
    for path, (new_path, old, old_tree, new_tree) in pairs.items():
        before, after, _ = _test_pair(old_tree, new_tree)
        deleted = new_path not in current.paths
        with_source: bool | None = None
        for label in sorted(before.keys() - after.keys()):
            if (path, label) in retained:
                continue
            test = before[label]
            key = removed_keys.get((path, label))
            if key and counts[key] == 1 and len(added.get(key, ())) == 1:
                continue
            try:
                direct, subject = _direct_subject(old_tree, test, base, current, edited=not deleted)
                if direct is False:
                    if deleted and not subject:
                        let_go.setdefault(path, []).append((label, test))
                    continue
                if direct is None:
                    if consolidated:
                        continue
                    if with_source is None:
                        with_source = deleted and _deleted_with_source(Path(path), old, old_tree, sources, base, current, programs)
                    if with_source:
                        let_go.setdefault(path, []).append((label, test))
                        continue
                    if len(after) >= len(before) or any(
                        (label.startswith(other) or other.startswith(label)) and min(len(label), len(other)) >= 8
                        for other in after
                    ):
                        continue
                alive = direct or _subject_alive(test.name, _subject_names(test), current)
            except (OSError, RuntimeError, UnicodeError, ValueError):
                findings.append(_not_checked(path, "cannot check where the test's subject is defined"))
                continue
            candidate = next((places[0] for other, places in added.items() if key and other[0] == key[0]), None)
            finding = _test_finding(path, label, test.lineno, alive, subject, candidate)
            (findings if alive else unknown).append(finding)
        if not with_source:
            for test in before.values():
                base_names.update(_subject_names(test))

    def _demote(finding: Diagnostic) -> Diagnostic:
        if finding.file_path in moved and finding.rule == REMOVED_TEST.rule:
            header = moved[finding.file_path]
            message = f"{finding.message} — the deleted file's header points at {header}" if header else finding.message
            return replace(finding, severity=Severity.INFO, message=message)
        return finding

    # The move fallback needs the old path even when Git detected a rename.
    after_move: list[Diagnostic] = []
    if let_go:
        try:
            left = git("diff", *diff_flags, "--no-renames", "--name-only", "-z", "--diff-filter=D", *args)
            calls: dict[str, set[str]] = {}
            for new_path, _, _, new_tree in pairs.values():
                for test in _tests(new_tree).values():
                    for node in ast.walk(test):
                        if isinstance(node, ast.Call):
                            name = node.func.attr if isinstance(node.func, ast.Attribute) else call_name(node)
                            if name:
                                calls.setdefault(name, set()).add(f'{new_path}:{test.lineno}')
            after_move = _after_move(base, current, left.split("\0"), let_go, calls)
        except RuntimeError:
            after_move = [_not_checked(path, "cannot tell whether what the deleted tests used has moved") for path in let_go]
    if _source_removed(diff, base_names) or replaced:
        # Keep the existing level and reporting threshold for ambiguous changes.
        # Added tests do not establish that a specific old assertion was replaced.
        return [_demote(replace(finding, severity=Severity.INFO)) if finding.rule == REMOVED_TEST.rule else finding for finding in findings] + after_move
    return [_demote(finding) for finding in findings] + unknown + after_move
