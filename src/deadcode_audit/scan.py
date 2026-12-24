"""Whole-codebase / diff-scoped scan: gather files, run detectors, score, render.

This is the unified surface aislop calls ``scan`` — one pass over a set of files producing a
``Diagnostic[]`` + a 0–100 score, rendered as terminal / JSON / SARIF / agent-prompt. Detectors
come from :mod:`deadcode_audit.detectors`, plus the whole-tree ``reachability/dead-symbol`` rule
(:func:`deadcode_audit.structure.reachability_scan.dead_symbol_diagnostics`) so ``ci`` gates on unreferenced symbols,
the ``reachability/duplicate-constant`` warning (:func:`~deadcode_audit.structure.reachability_scan.duplicate_constant_diagnostics`)
and the ``reachability/unread-result`` hint (:mod:`deadcode_audit.structure.unread_result`).
"""

from __future__ import annotations

import fnmatch
import re
from collections import Counter
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING

from deadcode_audit import config, diffscope, javascript, layout
from deadcode_audit.detectors import ml_results
from deadcode_audit.detectors.sabotage import (
    broken_import,
    protected_surface,
    removed_test,
    test_weakening,
    vacuous_test,
)
from deadcode_audit.diagnostic import Severity
from deadcode_audit.framework import Detector, run_detectors
from deadcode_audit.scoring import (
    DEFAULT_SMOOTHING,
    GOOD_THRESHOLD,
    OK_THRESHOLD,
    calculate_score,
)
from deadcode_audit.structure import architecture, reachability_scan, unread_result

if TYPE_CHECKING:
    from collections.abc import Sequence

    from deadcode_audit.diagnostic import Diagnostic
    from deadcode_audit.scoring import ScoreResult


@dataclass(frozen=True)
class ScanResult:
    """Outcome of a scan: the diagnostics, the score, and the file count scanned."""

    diagnostics: list[Diagnostic]
    score: ScoreResult
    file_count: int
    coverage: dict[str, int] | None = None
    uncovered: str | None = None  # set when part of the work was not looked at: the score is then not a verdict
    unattributed: list[Diagnostic] = field(default_factory=list)  # diff mode: findings with no valid line; reported, never scored or gated
    not_checked: list[str] = field(default_factory=list, compare=False)  # a rule had nothing to look at here: said aloud, never a finding, never scored or gated


UNCOMMITTED_NOT_COVERED = "uncommitted changes are not covered; rerun with --worktree"
INCOMPLETE_LABEL = "Incomplete"
SOURCE_SUFFIXES = javascript.SUFFIXES | {".py"}
_DIGITS = re.compile(r"\d+")
_UNREAD = unread_result.UNREAD_RESULT_RULE.rule
_SKIPPED_DIRS = frozenset({"node_modules", ".git", ".venv", "venv", "__pycache__", "mutants"})


def _iter_source_files(targets: list[Path]) -> list[Path]:
    """Expand target paths (files or directories) to repo-relative supported sources, deduplicated.

    Every returned path is repo-relative POSIX — a target written as an absolute path or with a
    ``./`` prefix is normalised the same way as a directory expansion, and a file reachable both
    explicitly and through a directory target is yielded once (a duplicate would double-penalise
    the score). Directory expansion skips vendored/virtualenv/cache directories.
    """
    files: list[Path] = []
    seen: set[Path] = set()
    for target in targets:
        abs_target = (layout.REPO_ROOT / target).resolve()
        if not abs_target.is_relative_to(layout.REPO_ROOT) or not abs_target.exists():
            raise ValueError(f"Target missing or outside checkout: {target}")
        if abs_target.is_dir():
            relative = (p.relative_to(layout.REPO_ROOT) for p in sorted(abs_target.rglob("*")) if p.is_file())
            candidates = (p for p in relative if p.suffix in SOURCE_SUFFIXES and not _SKIPPED_DIRS & set(p.parts))
        elif abs_target.suffix in SOURCE_SUFFIXES:
            candidates = (abs_target.relative_to(layout.REPO_ROOT),)
        else:
            continue  # unsupported file target: nothing to scan (unchanged behaviour)
        for rel in candidates:
            if rel not in seen:
                seen.add(rel)
                files.append(rel)
    return files


def resolve_target_files(
    paths: list[str],
    *,
    changed: bool,
    compare_branch: str,
    exclude: tuple[str, ...],
    worktree: bool = False,
) -> list[Path]:
    """Resolve scan/CI sources; other Python-only commands retain their discovery."""
    if changed:
        files = [path for path in diffscope.changed_files(compare_branch, suffixes=SOURCE_SUFFIXES, worktree=worktree)
                 if any(path.is_relative_to(root) for root in layout.source_roots())
                 and not layout.is_test_path(path)]
    else:
        files = _iter_source_files([Path(p) for p in paths]) if paths else layout.runtime_files(suffixes=SOURCE_SUFFIXES)
    if exclude:
        files = [f for f in files if not any(fnmatch.fnmatch(f.as_posix(), pat) for pat in exclude)]
    return files


def _python_diagnostics(files: list[Path], detectors: Sequence[Detector], dead_symbols: bool, cfg: config.DeadcodeConfig) -> list[Diagnostic]:
    sources = [(path, layout.read_text(path)) for path in files]
    diagnostics = run_detectors(sources, detectors)
    if dead_symbols:
        diagnostics += reachability_scan.dead_symbol_diagnostics(files)
        diagnostics += reachability_scan.duplicate_constant_diagnostics(files)
        diagnostics += architecture.shallow_module_diagnostics(files)
        if cfg.rule_severity.get(_UNREAD) != "off":
            diagnostics += unread_result.unread_result_diagnostics(files)
    return diagnostics


def _without_exact_duplicates(diagnostics: list[Diagnostic]) -> list[Diagnostic]:
    """Drop exact repeats: several diff rules report the same "not checked" note for one unparsable file.

    Measured 2026-11-27 on a file with a syntax error: four identical ``protected-surface/not-checked``
    lines for one path. Repeats carry no extra information and inflate the count.
    """
    seen: set[tuple[str, str, int, str]] = set()
    unique: list[Diagnostic] = []
    for finding in diagnostics:
        # "not checked" notes say one fact — this file was not read — whatever the wording of each rule;
        # a second note for the same path adds nothing.
        key = (finding.rule, finding.file_path, finding.line, "" if finding.rule.endswith("/not-checked") else finding.message)
        if key not in seen:
            seen.add(key)
            unique.append(finding)
    return unique


def _result(
    diagnostics: list[Diagnostic],
    count: int,
    cfg: config.DeadcodeConfig,
    detectors: Sequence[Detector],
    coverage: dict[str, int] | None = None,
    uncovered: str | None = None,
    unattributed: list[Diagnostic] | None = None,
    not_checked: list[str] | None = None,
) -> ScanResult:
    """Apply config severities and score ``diagnostics`` over ``count`` scanned files.

    With ``uncovered`` the score is capped below the "good" threshold and labelled Incomplete:
    a number computed over only part of the work must not read as Healthy/100.
    """
    diagnostics = config.apply_rule_severities(_without_exact_duplicates(diagnostics), cfg.rule_severity)
    specs = [spec for detector in detectors for spec in detector.rules] + list(architecture.RULES)
    style_rules = frozenset(spec.rule for spec in specs if spec.style)
    score = calculate_score(
        [d for d in diagnostics if d.rule != _UNREAD or d.severity is not Severity.INFO],  # a place to look at costs no points
        weights=cfg.weights or None,
        smoothing=cfg.smoothing if cfg.smoothing is not None else DEFAULT_SMOOTHING,
        source_file_count=count,
        good_threshold=cfg.good_threshold if cfg.good_threshold is not None else GOOD_THRESHOLD,
        ok_threshold=cfg.ok_threshold if cfg.ok_threshold is not None else OK_THRESHOLD,
        style_rules=style_rules,
    )
    if uncovered:
        good = cfg.good_threshold if cfg.good_threshold is not None else GOOD_THRESHOLD
        score = replace(score, score=min(score.score, good - 1), label=INCOMPLETE_LABEL)
    return ScanResult(
        diagnostics=diagnostics, score=score, file_count=count, coverage=coverage, uncovered=uncovered,
        unattributed=config.apply_rule_severities(unattributed or [], cfg.rule_severity),
        not_checked=not_checked or [],
    )


def run_scan(
    files: list[Path],
    detectors: Sequence[Detector],
    cfg: config.DeadcodeConfig,
    *,
    dead_symbols: bool = True,
) -> ScanResult:
    """Run all detectors over Python ``files``, apply config severities, and compute the score.

    The half-weight style set is derived from the active detectors' ``RuleSpec.style`` flags —
    the documented contract — so a rule declared ``style=True`` is always scored as style,
    never via a stale hardcoded list.
    """
    return _result(_python_diagnostics(files, detectors, dead_symbols, cfg), len(files), cfg, detectors)


def _new_since_base(head: list[Diagnostic], base: list[Diagnostic]) -> tuple[list[Diagnostic], list[Diagnostic]]:
    """Split the head findings that the base did not have into ``(caused, unattributed)``.

    Findings are matched by ``(rule, file, message with digits masked)`` as a multiset: a finding that only
    moved to another line, or whose counts in the message changed, existed on the base; a surplus one is new.
    That includes one on an untouched line, such as a symbol whose last caller the diff removed. One that
    points at no line of a file (``line < 1``, or a path that is not a file) is returned apart: shown in
    the report, never scored or gated.
    """
    unmatched = Counter(_finding_key(finding) for finding in base)
    caused: list[Diagnostic] = []
    unattributed: list[Diagnostic] = []
    for finding in head:
        key = _finding_key(finding)
        if unmatched[key] > 0:
            unmatched[key] -= 1
        elif finding.line < 1 or not (layout.REPO_ROOT / finding.file_path).is_file():
            unattributed.append(finding)
        else:
            caused.append(finding)
    return caused, unattributed


def _finding_key(finding: Diagnostic) -> tuple[str, str, str]:
    exact = finding.rule == _UNREAD  # its number says which value, not how many
    return finding.rule, finding.file_path, finding.message if exact else _DIGITS.sub("#", finding.message)


def _tree_findings(files: list[Path], detectors: Sequence[Detector], cfg: config.DeadcodeConfig) -> list[Diagnostic]:
    """Findings of the Python detectors, the directory rule and the optional local JS/TS backend over ``files``."""
    python = [path for path in files if path.suffix == ".py"]
    js = [path for path in files if path.suffix in javascript.SUFFIXES]
    findings = [*_python_diagnostics(python, detectors, True, cfg), *architecture.wide_directory_diagnostics(files), *ml_results.diagnostics()]
    return findings + javascript.run(js) if js else findings


def _whole_tree(cfg: config.DeadcodeConfig, compare_branch: str) -> list[Path]:
    return resolve_target_files([], changed=False, compare_branch=compare_branch, exclude=cfg.exclude)


def _findings_new_since_base(detectors: Sequence[Detector], cfg: config.DeadcodeConfig, compare_branch: str) -> tuple[list[Diagnostic], list[Diagnostic]]:
    """Scan the whole current tree and the merge-base tree; return what only the current tree has."""
    kept = set(diffscope.git_lines("ls-files", "--cached", "--others", "--exclude-standard"))  # ignored files are not the work
    head = _tree_findings([path for path in _whole_tree(cfg, compare_branch) if path.as_posix() in kept], detectors, cfg)
    with diffscope.base_tree(compare_branch) as base_root, layout.rooted_at(base_root):
        base = _tree_findings(_whole_tree(cfg, compare_branch), detectors, cfg)
    failed = [f for f in head + base if f.rule == _UNREAD and f.line < 1][:1]
    if failed:  # one side was not checked, so there is nothing to compare
        head = [f for f in head if f.rule != _UNREAD]
    caused, unattributed = _new_since_base(head, base)
    return caused, unattributed + failed


def run_source_scan(files: list[Path], detectors: Sequence[Detector], cfg: config.DeadcodeConfig, compare_branch: str | None = None, worktree: bool = False) -> ScanResult:
    """Compose native Python detectors and the optional local JS/TS backend.

    With ``compare_branch`` (diff mode) the whole tree is scanned on the head and on the merge base and only
    the findings the base did not have are kept; ``files`` (the changed sources) then only set the file count.
    """
    python = [path for path in files if path.suffix == ".py"]
    js = [path for path in files if path.suffix in javascript.SUFFIXES]
    uncovered = UNCOMMITTED_NOT_COVERED if compare_branch is not None and not worktree and diffscope.uncommitted_files() else None
    unattributed: list[Diagnostic] = []
    if compare_branch is None:
        findings = _tree_findings(files, detectors, cfg)
    else:
        findings, unattributed = _findings_new_since_base(detectors, cfg, compare_branch)
    sabotage_findings = [
        *protected_surface.diagnostics(compare_branch, worktree=worktree),
        *test_weakening.diagnostics(compare_branch, worktree=worktree),
        *vacuous_test.diagnostics(compare_branch, worktree=worktree),
        *removed_test.diagnostics(compare_branch, worktree=worktree),
        *broken_import.diagnostics(compare_branch, worktree=worktree),
    ]
    # Подсказка, а не фильтр: сообщение коммита пишет автор, поэтому уровень находки оно не меняет
    # (круг 101: «Remove threaded test» оказался настоящим ослаблением).
    subject = diffscope.commit_subject() if compare_branch is not None else None
    if subject:
        sabotage_findings = [
            replace(finding, detail=f"{finding.detail} · commit: {subject}" if finding.detail else f"commit: {subject}")
            for finding in sabotage_findings
        ]
    findings += sabotage_findings
    failed = [f for f in findings + unattributed if f.rule == _UNREAD and f.line < 1]
    findings, unattributed = ([f for f in found if f not in failed] for found in (findings, unattributed))
    not_checked = [*ml_results.not_checked(), *([protected_surface.NO_DIFF] if compare_branch is None else []), *(f"{f.rule}: {f.message}" for f in failed)]
    if not js:
        return _result(findings, len(python), cfg, detectors, uncovered=uncovered, unattributed=unattributed, not_checked=not_checked)
    return _result(findings, len(files), cfg, detectors, {"python": len(python), "javascript_typescript": len(js)}, uncovered, unattributed, not_checked)
