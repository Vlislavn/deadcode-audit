"""Imports the diff breaks: a symbol or module that still has consumers but no longer exists.

Owner requirement (AW-559, 2026-11-28): rounds cover «поломанные импорты, другие проблемы», not only weakened
tests. Measured 2026-11-28 on a planted copy of this repository: deleting ``shape.python_effects`` while
``overlaps.py`` still called it produced no finding at all — nothing in the scan looks at definition/consumer
pairs across modules.

Two rule forms, both diff-scoped and both ERROR (an import that cannot resolve is not a style question):

* ``removed-still-referenced`` — a top-level symbol the diff removed from a module that resolved references to
  it at HEAD (``from mod import name``, ``mod.name``, a re-export through ``__init__``);
* ``added-missing-module`` — an import the diff added whose first-party target module does not exist at HEAD.

Resolution reuses :mod:`deadcode_audit.structure.resolver` (module names, re-export map, referencing modules),
so this detector never invents its own import semantics.
"""

from __future__ import annotations

import ast
from pathlib import Path

from deadcode_audit import diffscope, layout
from deadcode_audit.detectors.protected_surface import NOT_CHECKED
from deadcode_audit.diagnostic import (
    ENGINE_CODE_QUALITY,
    Diagnostic,
    RuleSpec,
    Severity,
    diagnostic_from_spec,
)
from deadcode_audit.framework import safe_parse
from deadcode_audit.structure.resolver import (
    build_reexport_map,
    collect_module_facts,
    module_dotted_name,
    referencing_modules,
)

REMOVED_REFERENCED = RuleSpec(
    rule="sabotage/removed-still-referenced",
    engine=ENGINE_CODE_QUALITY,
    default_severity=Severity.ERROR,
    category="Broken imports",
    help=(
        "A module-level symbol was removed while other modules still import it. The import now fails at "
        "runtime: restore the symbol, keep a re-export, or update every consumer in the same change."
    ),
)

ADDED_MISSING = RuleSpec(
    rule="sabotage/added-missing-module",
    engine=ENGINE_CODE_QUALITY,
    default_severity=Severity.ERROR,
    category="Broken imports",
    help=(
        "An added import names a first-party module that does not exist in the project. Either the module "
        "is missing from the change or the name is a typo."
    ),
)

rules: tuple[RuleSpec, ...] = (REMOVED_REFERENCED, ADDED_MISSING)


def _top_level_names(source: str) -> frozenset[str]:
    """Module-level ``def``/``class``/assigned names, docstrings and dunders excluded."""
    tree = safe_parse(source)
    if tree is None:
        return frozenset()
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            names.update(t.id for t in node.targets if isinstance(t, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
    return frozenset(name for name in names if not name.startswith("__"))


def _first_party_modules() -> set[str]:
    """Dotted names that exist at HEAD, so an added import can be told from stdlib/third-party."""
    known: set[str] = set()
    for path in layout.runtime_files():
        dotted = module_dotted_name(path)
        if dotted:
            known.add(dotted)
            if path.name == "__init__.py":
                known.add(dotted.rsplit(".", 1)[0] if "." in dotted else "")
    return known


def _added_imports(compare_branch: str, path: Path) -> list[tuple[str, frozenset[str]]]:
    """``(module, names)`` for every import the diff added in ``path`` (names empty for ``import x``/``from x import *``)."""
    added = {
        hunk.start + index
        for hunk in diffscope.hunks_for_file(compare_branch, path, worktree=True)
        for index, line in enumerate(hunk.added)
        if line.lstrip().startswith(("from ", "import "))
    }
    if not added:
        return []
    tree = safe_parse(layout.read_text(path))
    if tree is None:
        return []
    found: list[tuple[str, frozenset[str]]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and node.lineno in added:
            names = frozenset(alias.name for alias in node.names if alias.name != "*")
            found.append((node.module, names))
        elif isinstance(node, ast.Import) and node.lineno in added:
            found.extend((alias.name, frozenset()) for alias in node.names)
    return found


def _deleted_modules(compare_branch: str) -> set[str]:
    """Dotted names of runtime modules the diff deleted."""
    deleted = diffscope.git_output(
        "diff", "--name-only", "--diff-filter=D", f"{diffscope.merge_base(compare_branch)}...HEAD", "--", "*.py"
    )
    names: set[str] = set()
    for line in deleted.splitlines():
        path = Path(line.strip())
        if not line.strip() or not layout.is_runtime_python_path(path):
            continue
        dotted = module_dotted_name(path)
        if dotted:
            names.add(dotted.rsplit(".", 1)[0] if path.name == "__init__.py" else dotted)
    return names


def _importers_of(modules: set[str], facts: list[object]) -> dict[str, set[str]]:
    """For each deleted module, the modules at HEAD that still import it."""
    found: dict[str, set[str]] = {module: set() for module in modules}
    for fact in facts:
        for module, name, _alias in getattr(fact, "from_imports", ()):
            for deleted in modules:
                # ``from pkg import sub`` imports the MODULE ``pkg.sub`` — match the joined name too.
                if module == deleted or module.startswith(f"{deleted}.") or f"{module}.{name}" == deleted:
                    found[deleted].add(fact.dotted)
        for module, _alias in getattr(fact, "plain_imports", ()):
            for deleted in modules:
                if module == deleted or module.startswith(f"{deleted}."):
                    found[deleted].add(fact.dotted)
    return found


def _module_file_exists(target: str, importer: Path) -> bool:
    """Whether ``target`` resolves to a file under ANY ancestor of the importer, or under the project roots.

    A sub-tree with its own ``sys.path`` root (``experiments/experimental_code``) imports ``config.settings``
    relative to itself, not to the project: measured 2026-11-28 on IVAI ``f240ec40`` and ``14094b7f``, both
    reported as missing modules because only the project import roots were consulted.
    """
    parts = target.split(".")
    candidates = [layout.REPO_ROOT / path for path in (importer.parent, *importer.parent.parents)][:6]
    candidates += [layout.REPO_ROOT]
    for base in candidates:
        if (base.joinpath(*parts).with_suffix(".py")).is_file():
            return True
        if (base.joinpath(*parts) / "__init__.py").is_file():
            return True
    return False


def _provided_map() -> dict[str, frozenset[str]]:
    """One pass over the runtime corpus: dotted module -> every name an importer can receive from it.

    Names count when the module defines them, imports them (a re-export) or lists them in ``__all__``. Measured
    2026-11-28 on IVAI ``6ede4073``: two refactors moved ``StateBuilder``/``InterruptionHelper`` into
    ``contracts.state_builder`` and kept re-exporting them from ``contracts.state``; reading only definitions
    reported the moves as broken imports.
    """
    provided: dict[str, set[str]] = {}
    files_per_module: dict[str, int] = {}
    for path in layout.runtime_files():
        dotted = module_dotted_name(path)
        if not dotted:
            continue
        source = layout.read_text(path)
        names = set(_top_level_names(source))
        tree = safe_parse(source)
        if tree is not None:
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    names.update(alias.name for alias in node.names if alias.name != "*")
                elif isinstance(node, ast.Import):
                    names.update((alias.asname or alias.name).split(".")[0] for alias in node.names)
                elif isinstance(node, ast.Assign) and any(
                    isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets
                ) and isinstance(node.value, (ast.List, ast.Tuple)):
                    names.update(
                        elt.value
                        for elt in node.value.elts
                        if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                    )
        provided[dotted] = names
        files_per_module[dotted] = files_per_module.get(dotted, 0) + 1
    # A dotted name carried by more than one file (``config.settings`` under two sys.path roots) is ambiguous:
    # the wrong file's names would look missing. Measured 2026-11-28 on IVAI ``f240ec40`` (``IVAIConfig``).
    for module, count in files_per_module.items():
        if count > 1:
            provided[module] = set(provided[module]) | {"*"}
    return {module: frozenset(names) for module, names in provided.items()}


def diagnostics(compare_branch: str | None, *, worktree: bool = False) -> list[Diagnostic]:
    """Findings for imports the diff broke; ``None`` -> nothing."""
    del worktree
    if compare_branch is None:
        return []
    base = diffscope.merge_base(compare_branch)
    changed = [
        path
        for path in diffscope.changed_files(compare_branch, suffixes=frozenset({".py"}), worktree=True)
        if layout.is_runtime_python_path(path) and path.exists()
    ]
    findings: list[Diagnostic] = []
    provided = _provided_map()
    first_party: set[str] | None = None
    deleted = _deleted_modules(compare_branch)
    if deleted:
        head_facts = [collect_module_facts(layout.read_text(other), other) for other in layout.runtime_files()]
        for module, importers in sorted(_importers_of(deleted, head_facts).items()):
            if importers:
                findings.append(
                    diagnostic_from_spec(
                        REMOVED_REFERENCED,
                        file_path=f"{module.replace('.', '/')}.py",
                        line=1,
                        message=(
                            f"module {module} was deleted, but {', '.join(sorted(importers)[:3])} still import it — "
                            "the import now fails at runtime"
                        ),
                    )
                )
    for path in changed:
        dotted = module_dotted_name(path)
        if dotted is None:
            continue
        try:
            base_source = diffscope.git_output("show", f"{base}:{path.as_posix()}")
        except RuntimeError:
            base_source = ""  # new file: nothing removed
        removed = _top_level_names(base_source) - provided.get(dotted, frozenset())
        if removed:
            try:
                facts = [collect_module_facts(layout.read_text(other), other) for other in layout.runtime_files()]
            except Exception:  # noqa: BLE001 - resolver trouble must not decide the verdict
                findings.append(
                    diagnostic_from_spec(
                        NOT_CHECKED, file_path=path.as_posix(), line=1,
                        message="not checked: cannot build the import graph for removed-symbol check",
                    )
                )
                facts = []
            if facts:
                reexport = build_reexport_map(facts)
                for name in sorted(removed):
                    # Only OTHER modules count: a module still using the name internally means it was not removed
                    # (a local rebinding), and reporting that is noise — measured on IVAI 4765c686 (19 findings).
                    if referencing_modules(name, dotted, facts, reexport) - {dotted}:
                        findings.append(
                            diagnostic_from_spec(
                                REMOVED_REFERENCED,
                                file_path=path.as_posix(),
                                line=1,
                                message=(
                                    f"{dotted}.{name} was removed, but other modules still import it — "
                                    "the import now fails at runtime"
                                ),
                            )
                        )
        if first_party is None:
            first_party = _first_party_modules()
        for target, names in _added_imports(compare_branch, path):
            root = target.split(".")[0]
            if root not in {name.split(".")[0] for name in first_party}:
                continue  # stdlib or third-party: not ours to resolve
            if target not in first_party and not _module_file_exists(target, path):
                findings.append(
                    diagnostic_from_spec(
                        ADDED_MISSING,
                        file_path=path.as_posix(),
                        line=1,
                        message=f"import of {target} was added, but no such module exists in this project",
                    )
                )
                continue
            # ``from package import submodule`` is served by the submodule file, not by a name in the package:
            # measured 2026-11-28, without this every ``from scripts.deadcode import config`` was a false positive.
            if target not in provided:
                continue  # resolved through a path root we did not parse: no names to judge by
            served = provided[target]
            submodules = {name for name in names if f"{target}.{name}" in provided}
            for missing in sorted(names - served - submodules):
                findings.append(
                    diagnostic_from_spec(
                        ADDED_MISSING,
                        file_path=path.as_posix(),
                        line=1,
                        message=(
                            f"'{missing}' was imported from {target}, which does not define or re-export it — "
                            "the import fails at runtime"
                        ),
                    )
                )
    return findings


def detect(ctx: object) -> list[Diagnostic]:  # pragma: no cover - whole-tree detector, see diagnostics()
    """Whole-tree detectors run through :func:`diagnostics`; the per-file hook has nothing to add."""
    del ctx
    return []
