"""Tier 5: coverage + mutation dead-code gate.

Selects the changed runtime files to mutate, drives mutmut against the narrowest test slice
that exercises them, and maps the mutmut summary to a pass/fail gate.
"""

from __future__ import annotations

import ast
import math
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, fields
from pathlib import Path
from typing import TYPE_CHECKING

from deadcode_audit import config, diffscope, layout

if TYPE_CHECKING:
    from collections.abc import Callable, MutableMapping
    from typing import Any

    from mutmut.configuration import Config


@dataclass(frozen=True)
class MutationGateStat:
    """Summarize the mutation outcomes that decide gate success."""

    killed: int
    survived: int
    no_tests: int
    timeout: int
    suspicious: int
    skipped: int
    not_checked: int
    check_was_interrupted_by_user: int
    segfault: int


DEFAULT_MIN_KILL_RATE = 0.70
DEFAULT_TEST_TIMEOUT_SECONDS = 5.0
MAX_TEST_TIMEOUT_SECONDS = 60.0
TEST_TIMEOUT_ENV = "DEADCODE_MUTMUT_TEST_TIMEOUT_SECONDS"


def mutation_test_timeout_seconds() -> float:
    """Return the bounded per-test safety budget for native mutation passes."""
    raw = os.environ.get(TEST_TIMEOUT_ENV, str(DEFAULT_TEST_TIMEOUT_SECONDS))
    value = float(raw)
    if not math.isfinite(value) or not 0 < value <= MAX_TEST_TIMEOUT_SECONDS:
        raise ValueError(f"{TEST_TIMEOUT_ENV} must be finite and within (0, {MAX_TEST_TIMEOUT_SECONDS}], got {raw!r}")
    return value


def min_kill_rate() -> float:
    """Return the mutation-score floor (``DEADCODE_MUTMUT_MIN_KILL_RATE``, validated)."""
    raw = os.environ.get("DEADCODE_MUTMUT_MIN_KILL_RATE")
    if raw is None:
        return DEFAULT_MIN_KILL_RATE
    value = float(raw)
    if not 0.0 <= value <= 1.0:
        raise ValueError(f"DEADCODE_MUTMUT_MIN_KILL_RATE must be within [0, 1], got {raw!r}")
    return value


def kill_rate(stat: MutationGateStat) -> float:
    """Killed fraction of checked mutants (killed+survived); 1.0 when none were checked."""
    checked = stat.killed + stat.survived
    return stat.killed / checked if checked else 1.0


def mutation_gate_failures(stat: MutationGateStat) -> list[str]:
    """Return blocking mutation failures for the dead-code gate.

    Harness-health categories (no associated tests, timeouts, suspicious runs,
    unchecked mutants, interrupts, segfaults) stay zero-tolerance — any count
    means the measurement itself is broken. ``survived`` is gated as a mutation
    score instead: killed/(killed+survived) must reach ``min_kill_rate()``.
    A run where NO mutant was actually checked (``killed + survived == 0``, e.g. every one
    skipped) also blocks: ``kill_rate`` would otherwise report a meaningless 1.0 for an
    unmeasured run. That degenerate line is listed alone when no zero-tolerance category fired
    (with those present the run is already blocked and the list stays minimal).
    A zero-survivor policy over whole changed files was unreachable by
    construction — survivors land on pre-existing lines of touched files
    (measured on the first run that ever reached the per-mutant phase:
    2447/9411 survivors spread across 35/38 files, kill rate 0.740).
    """
    blocking_counts = {
        "no_tests": stat.no_tests,
        "timeout": stat.timeout,
        "suspicious": stat.suspicious,
        "not_checked": stat.not_checked,
        "check_was_interrupted_by_user": stat.check_was_interrupted_by_user,
        "segfault": stat.segfault,
    }
    failures = [f"{name}={count}" for name, count in blocking_counts.items() if count > 0]
    checked = stat.killed + stat.survived
    total = checked + stat.skipped + sum(blocking_counts.values())
    if total > 0 and checked == 0 and not failures:
        # Degenerate measurement (e.g. every mutant skipped): kill_rate() reports 1.0 and no
        # per-category counter tripped, so the gate must fail rather than pass unmeasured.
        failures.append(f"no_mutants_checked total={total} (skipped={stat.skipped})")
    rate = kill_rate(stat)
    floor = min_kill_rate()
    if rate < floor:
        failures.append(f"kill_rate={rate:.3f}<floor={floor:.2f} (survived={stat.survived})")
    return failures


def mutation_gate_exit_code(stat: MutationGateStat) -> int:
    """Return the shell exit code for a mutation summary."""
    return 1 if mutation_gate_failures(stat) else 0


def _load_mutation_gate_stat() -> MutationGateStat:
    """Load the current mutmut summary from persisted mutation metadata."""
    import mutmut.__main__ as mutmut_main

    _, source_file_mutation_data_by_path = mutmut_main.collect_source_file_mutation_data(mutant_names=[])
    summary = mutmut_main.calculate_summary_stats(source_file_mutation_data_by_path)
    return MutationGateStat(**{f.name: getattr(summary, f.name) for f in fields(MutationGateStat)})


def _merge_base_files(compare_branch: str) -> tuple[str, set[str]]:
    """Return the merge base with ``compare_branch`` and the files tracked there."""
    merge_base = diffscope._git_output("merge-base", "HEAD", diffscope._resolve_compare_ref(compare_branch))
    return merge_base, set(diffscope.git_lines("ls-tree", "-r", "--name-only", merge_base))


def build_mutation_targets(paths: list[Path], *, compare_branch: str | None = None) -> list[Path]:
    """Return changed runtime files that should be mutated.

    Without a compare branch, preserve the path-only selection used by mypy.
    With one, exclude only files whose current AST exactly matches the merge-base
    AST. Added files remain targets; parsing and git failures propagate.
    """
    targets = [path for path in paths if config.is_mutation_target(path)]
    targets = sorted(dict.fromkeys(targets))
    if compare_branch is None:
        return targets
    merge_base, originals = _merge_base_files(compare_branch)
    selected = []
    for path in targets:
        current = ast.dump(ast.parse((layout.REPO_ROOT / path).read_bytes()), include_attributes=False)
        if path.as_posix() not in originals:
            selected.append(path)
            continue
        original = subprocess.check_output(["git", "show", f"{merge_base}:{path.as_posix()}"], cwd=layout.REPO_ROOT)
        if ast.dump(ast.parse(original), include_attributes=False) != current:
            selected.append(path)
    return selected


#: Mypy retains path-only selection without the optional AST comparison.
build_mypy_targets = build_mutation_targets


def mutation_unit_spans(source: str) -> list[tuple[int, int]]:
    """Return ``(first, last)`` line spans of mutmut's mutation units.

    A unit is a top-level function or a method of a top-level class (nested defs belong to
    the outermost unit); its span starts at the first decorator.
    """
    units: list[ast.AST] = []
    for node in ast.parse(source).body:
        if isinstance(node, ast.ClassDef):
            units.extend(n for n in node.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            units.append(node)
    return [
        (min([u.lineno, *(d.lineno for d in u.decorator_list)]), u.end_lineno or u.lineno)  # type: ignore[attr-defined]
        for u in units
    ]


def build_touched_lines(targets: list[Path], compare_branch: str) -> dict[str, frozenset[int]]:
    """Map each target to the lines of the functions its diff touched (merge-base..HEAD).

    Added files and files whose working tree differs from HEAD are left out of the map, which
    means "mutate everything". A file whose changed lines fall in no function (module- or
    class-level only) maps to an empty set, so nothing in it is mutated.
    """
    merge_base, originals = _merge_base_files(compare_branch)
    touched: dict[str, frozenset[int]] = {}
    for path in targets:
        name = path.as_posix()
        if name not in originals:
            continue
        dirty = subprocess.run(["git", "diff", "--quiet", "HEAD", "--", name], cwd=layout.REPO_ROOT, check=False)
        if dirty.returncode != 0:
            print(f"{name}: working tree differs from HEAD, mutating whole file", file=sys.stderr)
            continue
        diff_text = diffscope._git_output("diff", "-U0", f"{merge_base}..HEAD", "--", name)
        changed = diffscope.parse_touched_lines(diff_text)
        spans = mutation_unit_spans((layout.REPO_ROOT / path).read_text(encoding="utf-8"))
        selected = [(lo, hi) for lo, hi in spans if any(lo <= line <= hi for line in changed)]
        covered = {line for lo, hi in selected for line in range(lo, hi + 1)}
        if changed - {line for lo, hi in spans for line in range(lo, hi + 1)}:
            print(f"{name}: changed lines outside functions not mutated", file=sys.stderr)
        touched[name] = frozenset(covered)
    return touched


def build_mutation_copy_roots(paths: list[Path]) -> list[Path]:
    """Return broad source roots that mutmut must copy to run tests."""
    roots = layout.project_paths("mutation_roots", layout.source_roots())
    return sorted({root for root in roots if any(path == root or path.is_relative_to(root) for path in paths)})


def build_also_copy(base: list[Path], copy_roots: list[Path]) -> list[Path]:
    """Return mutmut's ``also_copy`` list: repo files the baseline suite reads inside ``mutants/``.

    ``tests/unit/scripts/*`` load repo-root ``scripts/*.py`` (check_file_size,
    check_layering) via ``Path(__file__)``-relative paths that resolve into
    ``mutants/`` at run time, so ``scripts/`` must be present there whenever it
    is not already a mutation copy root — otherwise the clean-test pass aborts
    the whole gate with FileNotFoundError before any mutant runs (red-from-birth
    on every src-only PR).
    """
    extras = layout.project_paths("mutation_also_copy", [])
    return [p for p in dict.fromkeys([*base, *extras]) if p not in copy_roots]


def reap_next_mutant_child(real_wait: Callable[[], tuple[int, int]], mutant_children: set[int]) -> tuple[int, int]:
    """Reap children until one of mutmut's own mutant forks exits; skip strays.

    mutmut's ``read_one_child_exit_status`` does a bare ``os.wait()`` and indexes
    its pid ledger with whatever pid comes back. The in-process stats/clean passes
    run the full suite in THIS process, and some tests leak zombie children
    (sandbox helpers, tracker processes) — a bare wait() reaps those too and
    KeyErrors the whole per-mutant phase (seen live: ``KeyError: 3752``). Strays
    are reaped and dropped; only pids recorded at fork time are returned.
    ``real_wait`` raising ``ChildProcessError`` (no children left) propagates —
    mutmut handles it.
    """
    while True:
        pid, wait_status = real_wait()
        if pid in mutant_children:
            mutant_children.discard(pid)
            return pid, wait_status


def build_mutation_test_roots(paths: list[Path]) -> list[str]:
    """Return the narrowest test roots that exercise the changed mutation targets.

    Narrowing to ``tests/unit/evals`` (for ``src/modules/evals`` + ``monorepo_eval.py``)
    or ``tests/scripts`` (for self-targets) is only valid when **every** changed file
    falls into one of those special categories. A general ``src/modules`` file is
    exercised by its own unit tests elsewhere in the tree (e.g. ``tests/unit/core``,
    ``tests/unit/domain``), so if the diff mixes a general src file with an evals or
    self-target file, the narrow roots would run *only* the eval/script tests against
    *all* mutants — leaving the general files' mutants exercised by nothing that asserts
    their behaviour, so they survive as false positives. In that case fall back to the
    full unit+scripts suite (which is a superset of the narrow roots).
    """
    mapping = config.load_deadcode_config(layout.REPO_ROOT).project.get("mutation_test_map", {})
    default_roots = [p.as_posix() for p in layout.project_paths("test_roots", [Path("tests")])]
    matched = []
    for path in paths:
        choices = [(prefix, tests) for prefix, tests in mapping.items() if path.is_relative_to(Path(prefix))]
        if not choices:
            return default_roots
        matched.extend(max(choices, key=lambda pair: len(pair[0]))[1])
    return sorted(set(matched)) or default_roots


def _configure_mutation_for_paths(paths: list[Path]) -> Config:
    """Configure native mutmut to copy broad roots and mutate exact changed files."""
    from mutmut.configuration import Config

    config_obj = Config.get()
    config_obj.source_paths = build_mutation_copy_roots(paths)
    config_obj.resolved_mutated_source_paths = [
        layout.REPO_ROOT / "mutants" / root for root in config_obj.source_paths
    ]
    config_obj.only_mutate = [path.as_posix() for path in paths]
    config_obj.also_copy = build_also_copy(list(config_obj.also_copy), config_obj.source_paths)
    config_obj.pytest_add_cli_args_test_selection = build_mutation_test_roots(paths)
    config_obj.mutate_only_covered_lines = True
    config_obj.use_setproctitle = False
    budget = mutation_test_timeout_seconds()
    explicit_budget = any(arg == "--timeout" or arg.startswith("--timeout=") for arg in config_obj.pytest_add_cli_args)
    if TEST_TIMEOUT_ENV in os.environ or not explicit_budget:
        config_obj.pytest_add_cli_args = [*config_obj.pytest_add_cli_args, f"--timeout={budget}"]
    config_obj.pytest_add_cli_args = [*config_obj.pytest_add_cli_args, "--timeout-method=signal"]
    return config_obj


def _reset_mutants_dir() -> None:
    """Remove persisted mutmut state so each gate run reflects current results."""
    mutants_dir = layout.REPO_ROOT / "mutants"
    if mutants_dir.exists():
        shutil.rmtree(mutants_dir)


def _preimport_native_libs() -> None:
    """Import torch/numpy once, before mutmut starts coverage instrumentation.

    Many ``src/modules`` paths pull ``torch`` transitively (langchain → transformers →
    torch). mutmut runs the suite several times in the SAME process (coverage, clean
    test, stats, per-mutant). torch's C ``_add_docstr`` raises
    ``RuntimeError: function '_has_torch_function' already has a docstring`` when its
    module body executes while coverage's tracer is active. Importing torch/numpy here
    — fully, before any coverage tracer is installed — caches them in ``sys.modules`` so
    every later ``import torch`` is a no-op and the crash cannot occur. torch is an
    optional extra (``[rag]``/``[overlap]``); when it is not installed there is nothing
    to pre-import and the transitive import never happens either, so the ImportError is
    the genuine "feature absent" boundary, not a swallowed failure.
    """
    try:
        import numpy  # noqa: F401
        import torch  # noqa: F401
    except ImportError:
        return


def purge_cached_test_modules(modules: MutableMapping[str, Any] | None = None) -> list[str]:
    """Drop cached test modules so each in-process pytest pass re-imports them fresh.

    mutmut runs several ``pytest.main()`` passes in ONE interpreter. A test that
    ``importlib.reload()``s a src module swaps every class object in that module's
    dict, while test modules cached from an earlier pass keep pre-reload class
    references — so ``pytest.raises``/``isinstance`` checks against post-reload
    classes fail only in later passes (seen live: ``UnknownConfigKeyError`` in
    test_config_layered, ``_ColorFormatter`` in the logging_config kill tests).
    Purging restores fresh-process semantics per pass; src modules stay cached.

    Leaf test modules are cached under TOP-LEVEL names (``test_config_layered``,
    dirs without ``__init__.py``), only package dirs under ``tests.*`` — so match
    by name for the package and by ``__file__`` path component for the rest.
    """
    if modules is None:
        modules = sys.modules
    purged = []
    for name, module in list(modules.items()):
        if name == "tests" or name.startswith("tests."):
            purged.append(name)
            continue
        module_file = getattr(module, "__file__", None)
        if module_file and "tests" in Path(module_file).parts:
            purged.append(name)
    for name in purged:
        del modules[name]
    return purged


def _patch_macos_proxy_lookup() -> None:
    """Stub urllib's macOS system-proxy lookup for the gate process tree.

    ``urllib.request.getproxies_macosx_sysconf`` routes through
    SystemConfiguration/CoreFoundation, which is fork-unsafe once the parent
    has initialized CF (guaranteed here by the in-process test passes). Any
    test that builds an httpx client inside a forked mutant child crashed the
    child with SIGSEGV (observed: 16 mutants "segfault", faulthandler stack
    ending in ``getproxies_macosx_sysconf``). Unit tests must not depend on
    host proxy config, so the gate pins the lookup to "no proxies".
    """
    import urllib.request

    # Detect the native capability rather than a statically narrowed platform:
    # the same gate module is type-checked on Linux and executed on macOS.
    if hasattr(urllib.request, "getproxies_macosx_sysconf"):
        urllib.request.getproxies_macosx_sysconf = lambda: {}  # type: ignore[assignment,attr-defined]


def _patch_pass_isolation() -> None:
    """Give parent passes and fork children private temps and a test safety budget."""
    import mutmut.__main__ as mm

    _orig_execute_pytest = mm.PytestRunner.execute_pytest

    def execute_pytest(self: Any, params: list[str], **kwargs: Any) -> int:
        purge_cached_test_modules()
        capture = getattr(sys.stdout, "catcher", None)
        mutation_test_timeout_seconds()
        with tempfile.TemporaryDirectory(prefix=f"deadcode-mutmut-{os.getpid()}-") as base:
            original_args = self._pytest_add_cli_args
            self._pytest_add_cli_args = [*original_args, f"--basetemp={base}/pytest"]
            try:
                result = int(_orig_execute_pytest(self, params, **kwargs))
            finally:
                self._pytest_add_cli_args = original_args
        if result != 0 and os.environ.get("MUTANT_UNDER_TEST") == "mutant_generation":
            if capture is not None:
                capture.dump_output()
            raise SystemExit(result)
        return result

    mm.PytestRunner.execute_pytest = execute_pytest


def _purge_original_source_modules() -> None:
    """Make test imports use copied sources, including the gate's own targets."""
    roots = [
        *(layout.REPO_ROOT / root for root in layout.source_roots()),
        *(layout.REPO_ROOT / root for root in layout.project_paths("import_roots", []) if root != Path(".")),
        Path(__file__).resolve().parent,
    ]
    for name, module in list(sys.modules.items()):
        # Native entry aliases are process infrastructure, not importable test targets.
        # inspect/coverage and multiprocessing require their identity to survive.
        if name in {"__main__", "__mp_main__"}:
            continue
        source = getattr(module, "__file__", None)
        if source and any(Path(source).resolve().is_relative_to(root.resolve()) for root in roots):
            del sys.modules[name]


def _restrict_coverage_to_touched(mutmut_main: Any, touched: dict[str, frozenset[int]]) -> Callable[[], None]:
    """Intersect mutmut's covered-line map with touched function lines; return an undo callable.

    mutmut only mutates nodes starting on a "covered" line, so narrowing that map narrows
    mutant generation (and therefore the gate's kill rate) to the touched functions.
    """
    real_gather = mutmut_main.gather_coverage

    def gather(runner: Any, source_files: Any) -> dict[str, set[int]]:
        covered = real_gather(runner, source_files)
        for name, lines in touched.items():
            key = str((Path("mutants") / name).absolute())
            if key in covered:
                covered[key] &= lines
        return covered

    mutmut_main.gather_coverage = gather
    return lambda: setattr(mutmut_main, "gather_coverage", real_gather)


def _run_tracked(mutmut_main: Any, touched: dict[str, frozenset[int]] | None) -> None:
    """Run mutmut with ``fork``/``wait`` wrapped so every mutant child is reaped, then restore both."""
    real_fork, real_wait = os.fork, os.wait
    mutant_children: set[int] = set()

    def tracking_fork() -> int:
        pid = real_fork()
        if pid:
            mutant_children.add(pid)
        return pid

    undo_restrict = _restrict_coverage_to_touched(mutmut_main, touched) if touched else None
    os.fork = tracking_fork  # type: ignore[assignment]
    os.wait = lambda: reap_next_mutant_child(real_wait, mutant_children)  # type: ignore[assignment]
    try:
        _purge_original_source_modules()
        mutmut_main._run([], None)
    finally:
        os.fork = real_fork  # type: ignore[assignment]
        os.wait = real_wait  # type: ignore[assignment]
        if undo_restrict is not None:
            undo_restrict()


def _run_mutmut_for_paths(paths: list[Path], touched: dict[str, frozenset[int]] | None = None) -> int:
    """Execute mutmut for the provided paths using the repo's shared config.

    ``touched`` (from ``build_touched_lines``) restricts mutants to those lines; ``None`` keeps
    whole-file mutation.
    """
    if touched is not None:
        paths = [p for p in paths if touched.get(p.as_posix()) != frozenset()]
        if not paths:
            print("No mutants: no touched functions vs compare branch")
            return 0
    if not paths:
        print("No mutation targets changed vs compare branch")
        return 0

    os.chdir(layout.REPO_ROOT)
    _reset_mutants_dir()
    _preimport_native_libs()
    _configure_mutation_for_paths(paths)
    import mutmut.__main__ as mutmut_main

    _patch_pass_isolation()
    _patch_macos_proxy_lookup()
    _run_tracked(mutmut_main, touched)
    stat = _load_mutation_gate_stat()
    if not any(vars(stat).values()):
        print("No mutants generated")
    print(f"Mutation kill rate: {kill_rate(stat):.1%} (killed={stat.killed}, survived={stat.survived}, floor={min_kill_rate():.0%})")
    exit_code = mutation_gate_exit_code(stat)
    if exit_code != 0:
        print(f"Mutation gate failed: {', '.join(mutation_gate_failures(stat))}")
    return exit_code


def run_mutmut_for_paths(paths: list[Path], touched: dict[str, frozenset[int]] | None = None) -> int:
    """Run the native driver while restoring the caller's working directory."""
    if not hasattr(os, "fork"):
        raise RuntimeError("Mutation requires POSIX fork; use Linux/macOS or WSL")
    original_cwd = Path.cwd()
    try:
        return _run_mutmut_for_paths(paths, touched)
    finally:
        os.chdir(original_cwd)
