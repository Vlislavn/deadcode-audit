"""Unified CLI for the dead-code module.

One ``argparse`` parser with a subcommand → handler registry (replacing the former
hand-written ``if args.command == ...`` chain that lived in two scripts). Entry point:
``python -m deadcode_audit <command>``.
"""

from __future__ import annotations

import argparse
import sys
from typing import TYPE_CHECKING, Any

from deadcode_audit import config, diffscope, layout, output
from deadcode_audit import scan as scan_mod
from deadcode_audit.diagnostic import Severity
from deadcode_audit.gates import history, mutation
from deadcode_audit.overlap import redundancy
from deadcode_audit.structure import reachability, vulture_gate

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path


EXIT_INCOMPLETE = 3  # `ci` ran but part of the work was not looked at; 1 = gate failed, 2 = operational error


def _print_paths(paths: list[Path], *, null_terminated: bool) -> int:
    """Print relative paths using newline or NUL delimiters."""
    if null_terminated:
        for path in paths:
            sys.stdout.write(path.as_posix())
            sys.stdout.write("\0")
        return 0
    for path in paths:
        print(path.as_posix())
    return 0


def _cmd_changed_python_files(args: argparse.Namespace) -> int:
    return _print_paths(diffscope.changed_python_files(args.compare_branch), null_terminated=args.null)


def _cmd_mypy_targets(args: argparse.Namespace) -> int:
    return _print_paths(mutation.build_mypy_targets(diffscope.changed_python_files(args.compare_branch)), null_terminated=args.null)


def _cmd_mutation_targets(args: argparse.Namespace) -> int:
    targets = mutation.build_mutation_targets(diffscope.changed_python_files(args.compare_branch), compare_branch=args.compare_branch)
    return _print_paths(targets, null_terminated=args.null)


def _cmd_run_mutmut_changed(args: argparse.Namespace) -> int:
    changed = mutation.build_mutation_targets(diffscope.changed_python_files(args.compare_branch))
    targets = mutation.build_mutation_targets(changed, compare_branch=args.compare_branch)
    if changed and not targets:
        print("No mutation targets: all changed runtime files are strictly AST-equivalent to compare branch")
        return 0
    touched = mutation.build_touched_lines(targets, args.compare_branch) if args.only_touched_functions else None
    return mutation.run_mutmut_for_paths(targets, touched)


def _cmd_runtime_consumer_check(args: argparse.Namespace) -> int:
    return reachability.runtime_consumer_check(diffscope.changed_python_files(args.compare_branch))


def _cmd_vulture_changed(args: argparse.Namespace) -> int:
    return vulture_gate.vulture_changed_check(args.compare_branch)


def _cmd_redundancy(args: argparse.Namespace) -> int:
    if args.paths:
        return redundancy.run_files(args.paths)
    return redundancy.run_check(args.compare_branch, threshold=args.clone_threshold, min_tokens=args.min_tokens)


def _execute_scan(args: argparse.Namespace) -> tuple[scan_mod.ScanResult, config.DeadcodeConfig]:
    """Resolve target files and run all detectors once; return the result and the loaded config.

    Returning the config alongside the result lets ``ci`` read ``fail_below`` without loading
    the config a second time.
    """
    from deadcode_audit.detectors import ALL_DETECTORS

    cfg = config.load_deadcode_config(layout.REPO_ROOT)
    changed = args.changed or args.worktree
    files = scan_mod.resolve_target_files(
        args.paths,
        changed=changed,
        compare_branch=args.compare_branch,
        exclude=cfg.exclude,
        worktree=args.worktree,
    )
    if not files and not changed:
        raise ValueError("No supported Python/JavaScript/TypeScript files found; check target paths/source_roots")
    return scan_mod.run_source_scan(files, ALL_DETECTORS, cfg, args.compare_branch if changed else None, args.worktree), cfg


def _run_scan(args: argparse.Namespace) -> scan_mod.ScanResult:
    return _execute_scan(args)[0]


def _cmd_scan(args: argparse.Namespace) -> int:
    result = _run_scan(args)
    modes = [name for name, requested in (("json", args.json), ("sarif", args.sarif), ("prompt", args.prompt)) if requested]
    if len(modes) > 1:
        print(f"warning: multiple output formats requested ({', '.join(modes)}); rendering {modes[0]}", file=sys.stderr)
    if args.json:
        print(output.render_json(result.diagnostics, result.score, files_scanned=result.file_count, coverage=result.coverage, uncovered=result.uncovered, unattributed=result.unattributed, not_checked=result.not_checked))
        return 0
    if args.sarif or args.prompt:  # these formats have no field for it: say it on stderr
        if result.uncovered:
            print(f"warning: {result.uncovered}", file=sys.stderr)
        print(output.render_sarif(result.diagnostics) if args.sarif else output.render_agent_prompt(result.diagnostics))
        return 0
    print(output.render_terminal(result.diagnostics, result.score, result.uncovered, result.unattributed, result.not_checked))
    # Only terminal-mode scans append history: --json/--sarif/--prompt and `ci` never touch the
    # trend file, so machine/automated runs cannot skew the human score history.
    if not args.no_history and not result.uncovered:  # a capped, partial score would skew the trend
        from datetime import UTC, datetime

        diags = result.diagnostics
        history.append_record(
            history.HistoryRecord(
                timestamp=datetime.now(UTC).isoformat(timespec="seconds"),
                score=result.score.score,
                label=result.score.label,
                errors=sum(1 for d in diags if d.severity is Severity.ERROR),
                warnings=sum(1 for d in diags if d.severity is Severity.WARNING),
                info=sum(1 for d in diags if d.severity is Severity.INFO),
                files=result.file_count,
            )
        )
    return 0


def _cmd_ci(args: argparse.Namespace) -> int:
    result, cfg = _execute_scan(args)
    fail_below = args.fail_below if args.fail_below is not None else (cfg.fail_below or 0)
    has_error = any(d.severity is Severity.ERROR for d in result.diagnostics)
    print(
        output.render_json(result.diagnostics, result.score, files_scanned=result.file_count, coverage=result.coverage, uncovered=result.uncovered, unattributed=result.unattributed, not_checked=result.not_checked)
        if args.json
        else output.render_terminal(result.diagnostics, result.score, result.uncovered, result.unattributed, result.not_checked)
    )
    if has_error or result.score.score < fail_below:
        print(f"deadcode ci gate FAILED: score={result.score.score} failBelow={fail_below} errors={has_error}", file=sys.stderr)
        return 1
    if result.uncovered:  # 3: neither clean (0), failed (1) nor operational error (2)
        print(f"deadcode ci gate INCOMPLETE: {result.uncovered}", file=sys.stderr)
        return EXIT_INCOMPLETE
    return 0


def _cmd_rules(_args: argparse.Namespace) -> int:
    from deadcode_audit.detectors import ALL_DETECTORS
    from deadcode_audit.framework import all_rule_specs
    from deadcode_audit.javascript import RULE_SPECS
    from deadcode_audit.structure.architecture import RULES as ARCHITECTURE_RULES
    from deadcode_audit.structure.reachability_scan import (
        DEAD_SYMBOL_RULE,
        DUPLICATE_CONSTANT_RULE,
    )

    from deadcode_audit.structure.unread_result import UNREAD_RESULT_RULE

    for spec in sorted([*all_rule_specs(ALL_DETECTORS), DEAD_SYMBOL_RULE, DUPLICATE_CONSTANT_RULE, UNREAD_RESULT_RULE, *ARCHITECTURE_RULES, *RULE_SPECS], key=lambda s: s.rule):
        style = " [style]" if spec.style else ""
        print(f"{spec.rule:<34} {spec.engine:<13} {spec.default_severity.value:<8} {spec.category}{style}")
    return 0


def _cmd_security(args: argparse.Namespace) -> int:
    """Gate security and swallowed errors without configurable rule disabling."""
    from deadcode_audit.detectors import exceptions, security

    paths = args.paths
    if any(not (layout.REPO_ROOT / path).exists() for path in paths):
        print("Security scan target does not exist", file=sys.stderr)
        return 1
    files = [f for f in scan_mod.resolve_target_files(paths, changed=False, compare_branch="main", exclude=())
             if f.suffix == ".py"]  # security rules are Python-only; JS/TS sources are not parsed here
    if not files:
        print("Security scan found no Python files", file=sys.stderr)
        return 1
    result = scan_mod.run_scan(files, (exceptions, security), config.DeadcodeConfig(), dead_symbols=False)
    print(output.render_terminal(result.diagnostics, result.score))
    return int(any(item.severity is Severity.ERROR for item in result.diagnostics))


def _cmd_trend(args: argparse.Namespace) -> int:
    print(history.render_trend(history.read_records(), limit=args.limit))
    return 0


def _cmd_overlaps(args: argparse.Namespace) -> int:
    from deadcode_audit.overlap import overlaps  # lazy: keeps cli import torch-free

    return overlaps.run(
        threshold=args.threshold,
        top=args.top,
        min_tokens=args.min_tokens,
        no_embed=not args.embed,
        model=args.model,
        as_json=args.json,
        paths=args.paths,
        show_all=args.all,
    )


def _cmd_reachability_scan(args: argparse.Namespace) -> int:
    from deadcode_audit.structure import (
        reachability_scan,  # lazy: parallels the other on-demand subcommands
    )

    return reachability_scan.run(top=args.top, as_json=args.json)


def _cmd_growth(args: argparse.Namespace) -> int:
    import json

    from deadcode_audit.gates import growth

    if args.hotspots:
        report = growth.hotspots(args.base, args.head, args.paths or None, args.top)
        print(json.dumps(report, indent=2) if args.json else growth.render_hotspots(report))
        return 0
    if not args.base:
        raise ValueError("growth: --base is required unless --hotspots is given")
    report = growth.compare(args.base, args.head, args.paths or None)
    print(json.dumps(report, indent=2) if args.json else growth.render(report))
    return 0


def _cmd_stub_sensitivity(args: argparse.Namespace) -> int:
    from deadcode_audit.gates import stub_sensitivity

    return stub_sensitivity.run(args.paths, args.compare_branch, as_json=args.json)


def _cmd_cycles(args: argparse.Namespace) -> int:
    from deadcode_audit.structure import cycles

    return cycles.run(as_json=args.json, advisory=args.advisory, strict_lazy=args.strict_lazy)


COMMANDS: dict[str, Callable[[argparse.Namespace], int]] = {
    "changed-python-files": _cmd_changed_python_files,
    "mypy-targets": _cmd_mypy_targets,
    "mutation-targets": _cmd_mutation_targets,
    "run-mutmut-changed": _cmd_run_mutmut_changed,
    "runtime-consumer-check": _cmd_runtime_consumer_check,
    "vulture-changed": _cmd_vulture_changed,
    "redundancy": _cmd_redundancy,
    "scan": _cmd_scan,
    "ci": _cmd_ci,
    "rules": _cmd_rules,
    "security": _cmd_security,
    "trend": _cmd_trend,
    "overlaps": _cmd_overlaps,
    "reachability-scan": _cmd_reachability_scan,
    "cycles": _cmd_cycles,
    "growth": _cmd_growth,
    "stub-sensitivity": _cmd_stub_sensitivity,
}


def _add_gate_commands(subparsers: Any) -> None:
    _with_compare(subparsers, "changed-python-files", "Print changed tracked Python files", null=True)
    _with_compare(subparsers, "mypy-targets", "Print changed files for the mypy dead-branch gate", null=True)
    _with_compare(subparsers, "mutation-targets", "Print changed files for the mutation dead-code gate", null=True)
    _with_compare(subparsers, "run-mutmut-changed", "Run mutmut against changed dead-code targets").add_argument(
        "--only-touched-functions",
        action="store_true",
        help="Mutate only functions whose lines the diff touched (kill rate over those mutants)",
    )
    _with_compare(subparsers, "runtime-consumer-check", "Fail when changed public symbols have no runtime consumer")
    _with_compare(subparsers, "vulture-changed", "Vulture gate on changed lines (blocks; advises candidates)")

    redundancy_parser = _with_compare(
        subparsers, "redundancy", "Block redundant transforms; advise near-duplicate functions"
    )
    redundancy_parser.add_argument("--clone-threshold", type=float, default=0.95)
    redundancy_parser.add_argument("--min-tokens", type=int, default=40)
    redundancy_parser.add_argument(
        "paths",
        nargs="*",
        help="Explicit files to check for reducible transforms (pre-commit mode). "
        "When omitted, runs the full diff-scoped scan against --compare-branch.",
    )


def _with_compare(subparsers: Any, name: str, help_text: str, *, null: bool = False) -> argparse.ArgumentParser:
    sub = subparsers.add_parser(name, help=help_text)
    sub.add_argument("--compare-branch", default="main")
    if null:
        sub.add_argument("--null", action="store_true", help="Print NUL-delimited paths")
    return sub


def _add_scan_args(parser_obj: argparse.ArgumentParser) -> None:
    parser_obj.add_argument("paths", nargs="*", help="Files/dirs to scan (default: configured roots)")
    parser_obj.add_argument("--compare-branch", default="main")
    parser_obj.add_argument(
        "--changed",
        action="store_true",
        help="Scan only changed src files vs --compare-branch",
    )
    parser_obj.add_argument(
        "--worktree",
        action="store_true",
        help="Like --changed, but diff the merge base against the working tree: "
        "uncommitted edits and new non-ignored files count, no commit needed",
    )


def _add_scan_commands(subparsers: Any) -> None:
    scan_parser = subparsers.add_parser("scan", help="Scan Python (and JS/TS) files and score 0–100")
    _add_scan_args(scan_parser)
    scan_parser.add_argument("--json", action="store_true", help="JSON output")
    scan_parser.add_argument("--sarif", action="store_true", help="SARIF 2.1.0 output")
    scan_parser.add_argument("--prompt", action="store_true", help="Emit an agent hand-off prompt")
    scan_parser.add_argument(
        "--no-history",
        action="store_true",
        help="Do not append to the score-history trend file",
    )

    ci_parser = subparsers.add_parser("ci", help="Scan and gate (exit 1 on errors or low score, 3 when uncommitted work was not covered)")
    _add_scan_args(ci_parser)
    ci_parser.add_argument("--json", action="store_true", help="JSON output")
    ci_parser.add_argument(
        "--fail-below",
        type=int,
        default=None,
        help="Override the failBelow score threshold",
    )

    subparsers.add_parser("rules", help="List detector rules")
    security_parser = subparsers.add_parser("security", help="Gate security and swallowed-error AST rules")
    security_parser.add_argument("paths", nargs="*", help="Files/dirs to scan (default: configured roots)")

    trend_parser = subparsers.add_parser("trend", help="Show score history")
    trend_parser.add_argument("--limit", type=int, default=20, help="Max records to show (0 = all)")


def _add_growth_command(subparsers: Any) -> None:
    growth_parser = subparsers.add_parser("growth", help="Size/churn facts between commits, without a bloat threshold")
    growth_parser.add_argument("--base", help="Exact base commit (not the merge base); with --hotspots, omit for the whole history of --head")
    growth_parser.add_argument("--head", default="HEAD", help="Exact head commit (default: HEAD)")
    growth_parser.add_argument("paths", nargs="*", help="Limit to these changed Python files (tests excluded)")
    growth_parser.add_argument("--json", action="store_true", help="Counts, deltas, churn and per-file coverage")
    growth_parser.add_argument("--hotspots", action="store_true", help="Rank non-test .py/.js/.jsx files by commits x lines x max complexity (ruff C901; Oxlint complexity for JS) and name each file's most complex function, over BASE..HEAD or all history")
    growth_parser.add_argument("--top", type=int, default=15, help="With --hotspots: keep the top N files (<= 0 = all)")


def _add_overlaps_command(subparsers: Any) -> None:
    # On-demand, advisory: full all-pairs semantic overlap audit (whole tree, NOT diff-scoped).
    overlaps_parser = subparsers.add_parser(
        "overlaps",
        help="All-pairs function-overlap audit (advisory)",
    )
    overlaps_parser.add_argument("paths", nargs="*", help="Source files/dirs (default: configured source_roots)")
    overlaps_parser.add_argument("--threshold", type=float, default=0.55)
    overlaps_parser.add_argument("--top", type=int, default=50, help="Keep the top N pairs (<= 0 = all)")
    overlaps_parser.add_argument("--min-tokens", type=int, default=40)
    overlaps_parser.add_argument(
        "--embed",
        action="store_true",
        help="Also run pass 2, embedding candidates (opt-in: on the labelled corpus it found 0 real pairs pass 1 missed)",
    )
    overlaps_parser.add_argument("--no-embed", action="store_true", help="Pass 1 only (the default; kept for compatibility)")
    overlaps_parser.add_argument(
        "--model",
        default="codesage/codesage-small-v2",
        help="Pass-2 HF code-embedding model id ([embeddings] extra); codesage-small-v2 (pinned) by default",
    )
    overlaps_parser.add_argument("--all", action="store_true", help="Also list demoted pairs (bodies that touch SQL/HTTP/argparse/await; JS/TS pass 1), tagged with the reason")
    overlaps_parser.add_argument("--json", action="store_true", help="JSON output")


def _add_audit_commands(subparsers: Any) -> None:
    _add_growth_command(subparsers)
    _add_overlaps_command(subparsers)

    # On-demand, advisory: whole-tree dead-symbol reachability scan (every runtime public symbol, NOT diff-scoped).
    reachability_scan_parser = subparsers.add_parser(
        "reachability-scan",
        help="Whole-tree dead-symbol scan (advisory)",
    )
    reachability_scan_parser.add_argument(
        "--top",
        type=int,
        default=40,
        help="Max lower-confidence (decorated/unresolved) rows to show; orphaned + test-only always print (0 = all)",
    )
    reachability_scan_parser.add_argument("--json", action="store_true", help="JSON output (always the complete list)")

    # Import-cycle guard (Tarjan SCC over src/ modules). Blocks by default; --advisory for the whole-tree audit.
    cycles_parser = subparsers.add_parser(
        "cycles",
        help="Detect circular imports (blocks unless --advisory)",
    )
    cycles_parser.add_argument(
        "--advisory",
        action="store_true",
        help="Report only, always exit 0",
    )
    cycles_parser.add_argument("--json", action="store_true", help="JSON output")
    cycles_parser.add_argument(
        "--strict-lazy",
        action="store_true",
        help="Count function-local (lazy) imports as hard cycle edges (soft cycles then block)",
    )

    stub_parser = _with_compare(
        subparsers, "stub-sensitivity", "Stub each function body; report functions no test notices (advisory)"
    )
    stub_parser.add_argument("paths", nargs="*", help="Files to audit (default: changed runtime files vs --compare-branch)")
    stub_parser.add_argument("--json", action="store_true", help="JSON output")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Python dead-code and Python/JavaScript/TypeScript quality audit")
    subparsers = parser.add_subparsers(dest="command", required=True)
    _add_gate_commands(subparsers)
    _add_scan_commands(subparsers)
    _add_audit_commands(subparsers)
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the dead-code gate CLI.

    Expected operational failures — missing target files, invalid config/env values, failed
    tool invocations (``ValueError``/``TypeError``/``RuntimeError``/``OSError``) — print a
    one-line message to stderr and exit 2 instead of a raw traceback; anything else is a
    genuine bug and still surfaces as one.
    """
    args = _build_parser().parse_args(argv)
    try:
        return COMMANDS[args.command](args)
    except (ValueError, TypeError, RuntimeError, OSError) as exc:
        print(f"deadcode-audit error: {exc}", file=sys.stderr)
        return 2
