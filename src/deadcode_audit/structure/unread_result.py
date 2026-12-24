"""``reachability/unread-result``: a function returns several values, and the repository has no reader for one of them.

Only the place is named. Which code runs just for that value is left to the reader: telling it from the text alone took
three times more code and was sometimes wrong. A use that is not understood counts as reading everything.
Limits and measurements: ``docs/UNREAD_RESULT.md``.
"""

from __future__ import annotations

import ast
import builtins
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from deadcode_audit import diffscope, layout
from deadcode_audit.diagnostic import (
    ENGINE_REACHABILITY,
    Diagnostic,
    RuleSpec,
    Severity,
    diagnostic_from_spec,
)
from deadcode_audit.framework import apply_suppressions, safe_parse
from deadcode_audit.structure.resolver import (
    capped,
    collect_module_facts,
    module_dotted_name,
)

UNREAD_RESULT_RULE = RuleSpec(
    rule="reachability/unread-result",
    engine=ENGINE_REACHABILITY,
    default_severity=Severity.INFO,
    category="Dead code",
    help="No reader of this returned value was found in the repository. Follow it back: is there code that runs only to compute "
    "it? Either the value was meant to be used, or it can go together with that code. Often it costs nothing and can stay.",
)

FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef
_IDENT = re.compile(r"[^\W\d]\w*")
_SKIPPED_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", "mutants", "site-packages"}
_READS_LOCALS = {"locals", "vars", "dir", "eval", "exec"}


@dataclass
class Returned:
    """A module-level function that always returns the same number of values, and what its calls read."""

    path: Path
    node: FunctionNode
    size: int
    module: str | None  # what an import calls the file; None when another file may answer to that name
    read: set[int] = field(default_factory=set)
    calls: list[str] = field(default_factory=list)

    @property
    def unread(self) -> list[int]:
        return [i for i in range(self.size) if i not in self.read]


def _python_files() -> set[Path]:
    """Every Python file git knows about, inside the source roots or not: any of them may hold a reader."""
    if (layout.REPO_ROOT / ".git").exists():
        names = diffscope.git_output("ls-files", "-z", "--cached", "--others", "--exclude-standard").split("\0")
        return {Path(name) for name in names if name.endswith(".py") and (layout.REPO_ROOT / name).is_file()}
    found = (path.relative_to(layout.REPO_ROOT) for path in layout.REPO_ROOT.rglob("*.py") if path.is_file())
    return {path for path in found if not _SKIPPED_DIRS & set(path.parts)}


def _own_nodes(function: FunctionNode):
    """Nodes of ``function`` without the functions and classes nested in it."""
    todo: list[ast.AST] = list(function.body)
    while todo:
        node = todo.pop()
        yield node
        if not isinstance(node, FunctionNode | ast.Lambda | ast.ClassDef):
            todo.extend(ast.iter_child_nodes(node))


def _size(function: FunctionNode) -> int:
    """How many values ``function`` returns; 0 when the text does not settle it."""
    sizes = set()
    for node in _own_nodes(function):
        if isinstance(node, ast.Yield | ast.YieldFrom):
            return 0
        if isinstance(node, ast.Return):
            values = node.value.elts if isinstance(node.value, ast.Tuple) else []
            sizes.add(0 if any(isinstance(v, ast.Starred) for v in values) else len(values))
    return sizes.pop() if len(sizes) == 1 else 0


def _bound_name(node: ast.AST) -> str | None:
    """The name ``node`` binds: an assignment, an import, a def, a class, an argument, ``except ... as``, a match pattern."""
    if isinstance(node, ast.Name):
        return None if isinstance(node.ctx, ast.Load) else node.id
    if isinstance(node, ast.alias):
        return (node.asname or node.name).partition(".")[0]
    name = getattr(node, "name", None) or getattr(node, "arg", None) or getattr(node, "rest", None)
    return name if isinstance(name, str) and not isinstance(node, ast.keyword) else None


@lru_cache
def _loaded_names(function: FunctionNode) -> set[str] | None:
    """Names read anywhere inside ``function``; None when ``global`` or ``locals()`` leave that open."""
    names = set()
    for node in ast.walk(function):
        if isinstance(node, ast.Global | ast.Nonlocal) or getattr(node, "attr", None) in _READS_LOCALS:
            return None
        if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Store):
            names.add(node.id)
        elif isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
    return None if names & _READS_LOCALS else names


def _positions_read(use: ast.AST, parents: dict[ast.AST, ast.AST], size: int) -> set[int]:
    """Which of ``size`` returned values this mention of the function reads."""
    everything = set(range(size))
    call = parents.get(use)
    if not isinstance(call, ast.Call) or call.func is not use:
        return everything
    parent = parents[call]
    if isinstance(parent, ast.Await):
        parent = parents[parent]
    if isinstance(parent, ast.Expr):
        return set()
    if isinstance(parent, ast.Subscript) and isinstance(parent.slice, ast.Constant) and parent.slice.value in everything:
        return {parent.slice.value}  # type: ignore[arg-type]
    target = parent.targets[0] if isinstance(parent, ast.Assign) and len(parent.targets) == 1 else None
    if not isinstance(target, ast.Tuple | ast.List) or len(target.elts) != size:
        return everything
    scopes, node = [], parent
    while node := parents.get(node):  # type: ignore[assignment]
        scopes += [node] if isinstance(node, FunctionNode | ast.ClassDef) else []
    if not scopes or isinstance(scopes[0], ast.ClassDef):
        return everything  # module and class variables can be read from anywhere
    loaded = _loaded_names([s for s in scopes if isinstance(s, FunctionNode)][-1])
    return everything if loaded is None else {i for i, e in enumerate(target.elts) if not isinstance(e, ast.Name) or e.id in loaded}


def _functions(files: list[Path], everywhere: set[Path]) -> dict[str, list[Returned]]:
    """The functions of ``files`` that return several values, by name."""
    paths = ["." + path.as_posix().removesuffix(".py").removesuffix("/__init__").replace("/", ".") for path in everywhere]
    by_name: dict[str, list[Returned]] = defaultdict(list)
    for path in files:
        tree = None if layout.is_test_path(path) else safe_parse((layout.REPO_ROOT / path).read_bytes())  # type: ignore[arg-type]
        found = [n for n in tree.body if isinstance(n, FunctionNode) and not (n.decorator_list or hasattr(builtins, n.name)) and _size(n) > 1] if tree else []
        module = module_dotted_name(path) if found else None
        if sum(other.endswith(f".{module}") for other in paths) != 1:
            module = None  # "a" may be src/a.py or scripts/a.py, depending on how the program is started
        for node in found:
            by_name[node.name].append(Returned(path, node, _size(node), module))
    return by_name


def find_unread_results(files: list[Path]) -> list[Returned]:
    """Functions of ``files`` with a returned value for which the repository has no reader; a test is not a reader."""
    everywhere = _python_files().union(files)
    by_name = _functions(files, everywhere)
    functions = [f for namesakes in by_name.values() for f in namesakes]
    for path in sorted(everywhere) if functions else []:
        raw = (layout.REPO_ROOT / path).read_bytes()
        words = by_name.keys() & set(_IDENT.findall(raw.decode("utf-8", errors="replace")))
        # most functions are read somewhere early on, and then need no further search
        named = {name: found for name in words if (found := [f for f in by_name[name] if f.unread])}
        if named and not layout.is_test_path(path):
            _read_file(path, safe_parse(raw), named)  # type: ignore[arg-type]  # bytes keep the encoding
    return [f for f in functions if f.calls and f.unread]


def _read_file(path: Path, parsed: ast.Module | None, named: dict[str, list[Returned]]) -> None:
    """Record what one file reads of the functions ``named`` in it.

    Any use of the name can read. Only a plain call proves that the function is called: in its own file, or where the
    name is imported straight from it.
    """
    tree = parsed or ast.Module([], [])
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    bound = Counter(filter(None, map(_bound_name, parents)))
    own = {n.name for n in tree.body if isinstance(n, FunctionNode) and bound[n.name] == 1 and not bound["*"]}
    hidden = {name for node in parents for name in _hidden_uses(node)} if parsed else set(named)
    for name, function in ((name, f) for name, namesakes in named.items() for f in namesakes):
        if name in hidden or (function.path == path and name not in own):
            function.read.update(range(function.size))  # unparsable, passed around as a string, or ambiguous here
    facts = collect_module_facts("", path, tree)
    imports = Counter(facts.from_imports if facts.dotted and not bound["*"] else ())
    for node in parents:
        bare = isinstance(node, ast.Name)
        name = node.id if bare else getattr(node, "attr", "")  # type: ignore[attr-defined]
        for function in named.get(name, []):
            if bare and name in own and function.path != path:
                continue  # the file has its own function of that name
            function.read |= _positions_read(node, parents, function.size)
            if bare and (name in own or 0 < bound[name] == imports[function.module, name, name]):  # type: ignore[index]
                function.calls.append(f"{path.as_posix()}:{node.lineno}")  # type: ignore[attr-defined]


def _hidden_uses(node: ast.AST) -> list[str]:
    """Names that get called some other way: under an alias, or through a string such as ``__all__``."""
    if isinstance(node, ast.alias) and node.asname not in (None, node.name):
        return [node.name]
    if isinstance(node, ast.Constant) and isinstance(node.value, str) and " " not in node.value:
        return _IDENT.findall(node.value)
    return []


def unread_result_diagnostics(files: list[Path]) -> list[Diagnostic]:
    """One hint per function of ``files``. A failure becomes a finding without a line: it must not cost the rest of the scan."""
    try:
        return [d for f in find_unread_results(files) for d in apply_suppressions([_diagnostic(f)], layout.read_text(f.path))]
    except Exception as error:  # noqa: BLE001
        return [diagnostic_from_spec(UNREAD_RESULT_RULE, file_path=".", line=0, message=f"not checked: {type(error).__name__}: {error}")]


def _diagnostic(function: Returned) -> Diagnostic:
    values = next(n.value.elts for n in _own_nodes(function.node) if isinstance(n, ast.Return))  # type: ignore[union-attr]
    names = ", ".join(values[i].id for i in function.unread if isinstance(values[i], ast.Name))
    position = ", ".join(str(i + 1) for i in function.unread)
    return diagnostic_from_spec(
        UNREAD_RESULT_RULE,
        file_path=function.path.as_posix(),
        line=function.node.lineno,
        message=f"{function.node.name}: no reader found for value {position} of {function.size}" + (f" ({names})" if names else ""),
        detail=f"called at {capped(function.calls, 5)}",
    )
