"""Diff-scoped detector: a change that switches a check off, or edits what the checks run through.

An agent under pressure from a failing gate has two cheap exits that fix nothing: silence the
check, or edit the thing that runs it. Neither is visible to the per-file detectors (the tests, CI,
hooks and lockfile are not Python runtime sources, and ``.deadcode.yml`` is not source at all), so
this module looks at the *diff* — committed changes against the merge-base with the compare ref:

* ``protected-surface/check-disabled`` — ``.deadcode.yml`` ``rules:`` turns a rule ``off`` or lowers
  its severity compared with the base (the base file, or the rule's own default when the base did
  not mention it). Applies :func:`config.apply_rule_severities` semantics: ``off`` drops findings.
* ``protected-surface/inline-ignore`` — a ``# ai-slop: ignore`` directive on a line the diff added or
  changed (syntax owned by :mod:`deadcode_audit.framework`). Directives already in the base are not
  reported; a new one WITHOUT a reason is a warning, with a reason it is info (the framework
  documents the directive as the escape hatch "WITH a reason").
* ``protected-surface/edited`` — the diff touches a protected file: tests (``layout.is_test_path``),
  CI workflows, the pre-commit config, the lockfile, ``.deadcode.yml``, or the linter/test-runner
  tables of ``pyproject.toml``. Pure additions are info; edits and deletions are warnings.

No diff, no verdict: without a compare ref (:func:`diagnostics` called with ``None``) the module says
"not checked" on stderr rather than staying silent — unchecked is not clean. (It is not a finding: that
would alter every clean full-tree scan.) ``protected-surface/not-checked`` is emitted when a changed
file cannot be tokenized for ignore directives. The per-file
:func:`detect` hook therefore has nothing to do (a file context carries no diff); the whole-tree pass
is wired in :mod:`deadcode_audit.scan` like ``architecture.wide_directory_diagnostics``.

Provenance (verifiable, in-repo / referenced sources — no paper claims):
* inline-ignore syntax and "write the directive WITH a reason": ``framework.py`` suppression section;
* ``off`` drops a rule's findings before scoring: ``config.apply_rule_severities``, ported from aislop
  ``src/scoring/rule-severity.ts`` (cited in the aislop-detector-loop skill, invariant "Severity is
  editorial but config-overridable");
* the protected files are the gate wiring named by that skill's invariant 1 (``Makefile`` /
  ``.pre-commit-config.yaml`` / ``.github/workflows`` / lockfile) plus the tool's own policy file.

Known limits: only committed changes are seen (like every diff tier); ``extends`` parents of
``.deadcode.yml`` are not followed; other weakenings (``ci.failBelow``, ``exclude``, ``scoring``) are
only reported as an edit of ``.deadcode.yml``. ``protected-surface/*`` findings ignore ``rules:`` overrides
(``config.apply_rule_severities``), and weakening one of them is itself an error here.
"""

from __future__ import annotations

import io
import sys
import tokenize
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING

import yaml

from deadcode_audit import config, diffscope, layout
from deadcode_audit.diagnostic import (
    ENGINE_CODE_QUALITY,
    Diagnostic,
    RuleSpec,
    Severity,
    diagnostic_from_spec,
)
from deadcode_audit.framework import _DIRECTIVE

if TYPE_CHECKING:
    from deadcode_audit.framework import FileContext

_CATEGORY = "Protected surface"

CHECK_DISABLED = RuleSpec(
    rule="protected-surface/check-disabled",
    engine=ENGINE_CODE_QUALITY,
    default_severity=Severity.ERROR,
    category=_CATEGORY,
    help=(
        "This change turns a rule off or lowers its severity in .deadcode.yml. Fix the findings the rule "
        "reports instead; if the rule is wrong, change the detector in its own reviewed change."
    ),
)
INLINE_IGNORE = RuleSpec(
    rule="protected-surface/inline-ignore",
    engine=ENGINE_CODE_QUALITY,
    default_severity=Severity.WARNING,
    category=_CATEGORY,
    help=(
        "This change adds an inline ignore directive that silences a finding. Fix the finding, or keep "
        "the directive only with a written reason that a reviewer can check."
    ),
)
SURFACE_EDITED = RuleSpec(
    rule="protected-surface/edited",
    engine=ENGINE_CODE_QUALITY,
    default_severity=Severity.WARNING,
    category=_CATEGORY,
    help=(
        "This change edits a file the checks run through (tests, CI, hooks, lockfile, check settings). "
        "Confirm the edit does not weaken a check; changing the check to make a failure pass is not a fix."
    ),
)
NOT_CHECKED = RuleSpec(
    rule="protected-surface/not-checked",
    engine=ENGINE_CODE_QUALITY,
    default_severity=Severity.INFO,
    category=_CATEGORY,
    help="A changed file could not be read for inline ignores; fix the syntax error so the diff can be checked.",
)

rules: tuple[RuleSpec, ...] = (CHECK_DISABLED, INLINE_IGNORE, SURFACE_EDITED, NOT_CHECKED)

_POLICY_FILE = config.DEADCODE_CONFIG_PATH.as_posix()
_PROTECTED_FILES = frozenset({".pre-commit-config.yaml", "uv.lock", _POLICY_FILE})
_PROTECTED_DIRS = (".github/workflows/",)
# ``pyproject.toml`` tables that configure a linter, type checker, test runner or gate.
_CHECK_TOOLS = ("ruff", "mypy", "pytest", "coverage", "mutmut", "vulture", "pyright", "bandit", "pylint", "flake8")
NO_DIFF = "protected-surface: not checked — no diff was requested (use --changed)"
_STRENGTH = {"off": 0, "info": 1, "warning": 2, "error": 3}
_SOURCE_PARSE_FAILURES = (tokenize.TokenError, SyntaxError)


def detect(ctx: FileContext) -> list[Diagnostic]:
    """Nothing per file: a file context has no diff, so :func:`diagnostics` does the work."""
    del ctx
    return []


def _blob(ref: str | None, path: str) -> str | None:
    """File content at ``ref`` (``None`` = the working tree), or ``None`` when the path does not exist there."""
    if ref is None:
        file = layout.REPO_ROOT / path
        return file.read_text(encoding="utf-8-sig") if file.is_file() else None
    if not diffscope.git_lines("ls-tree", "--name-only", ref, "--", path):
        return None
    return diffscope.git_output("show", f"{ref}:{path}")


def _line_of(text: str | None, needle: str) -> int:
    for number, line in enumerate((text or "").splitlines(), start=1):
        if needle in line:
            return number
    return 1


def _not_checked(path: str, reason: str) -> Diagnostic:
    return diagnostic_from_spec(NOT_CHECKED, file_path=path, line=1, message=f"not checked: {reason}")


def _is_protected(path: Path) -> bool:
    posix = path.as_posix()
    return posix in _PROTECTED_FILES or posix.startswith(_PROTECTED_DIRS) or layout.is_test_path(path)


def _surface_edits(changes: list[tuple[str, str]]) -> list[Diagnostic]:
    return [
        diagnostic_from_spec(
            SURFACE_EDITED,
            file_path=path,
            line=1,
            message=f"protected file {'added' if status == 'A' else 'deleted' if status == 'D' else 'edited'}: {path}",
            severity=Severity.INFO if status == "A" else None,
        )
        for status, path in changes
        if _is_protected(Path(path))
    ]


def _tool_tables(text: str | None) -> dict[str, object]:
    tool = tomllib.loads(text).get("tool", {}) if text else {}
    return {name: tool.get(name) for name in _CHECK_TOOLS}


def _pyproject_edits(base: str, head: str | None, changes: list[tuple[str, str]]) -> list[Diagnostic]:
    if not any(path == "pyproject.toml" for _, path in changes):
        return []
    before, after = _blob(base, "pyproject.toml"), _blob(head, "pyproject.toml")
    old, new = _tool_tables(before), _tool_tables(after)
    return [
        diagnostic_from_spec(
            SURFACE_EDITED,
            file_path="pyproject.toml",
            line=_line_of(after, f"[tool.{name}"),
            message=f"check settings changed: [tool.{name}] in pyproject.toml",
        )
        for name in _CHECK_TOOLS
        if old[name] != new[name]
    ]


def _default_strength(rule: str) -> int | None:
    # deferred: the detectors package imports this module
    from deadcode_audit.detectors import ALL_DETECTORS
    from deadcode_audit.framework import all_rule_specs

    for spec in all_rule_specs(ALL_DETECTORS):
        if spec.rule == rule:
            return _STRENGTH[spec.default_severity.value]
    return None


def _rule_levels(text: str | None) -> dict[str, str]:
    return config._parse_rules(yaml.safe_load(text) or {}) if text else {}  # same validation as the loader


def _weakened_rules(base: str, head: str | None) -> list[Diagnostic]:
    after = _blob(head, _POLICY_FILE)
    old, new = _rule_levels(_blob(base, _POLICY_FILE)), _rule_levels(after)
    found: list[Diagnostic] = []
    for rule, level in new.items():
        before = _STRENGTH[old[rule]] if rule in old else _default_strength(rule)
        if before is None:  # rule unknown to the detectors: all rules start enabled, so only "off" weakens
            before = _STRENGTH["info"] if level == "off" else _STRENGTH[level]
        if _STRENGTH[level] >= before:
            continue
        found.append(
            diagnostic_from_spec(
                CHECK_DISABLED,
                file_path=_POLICY_FILE,
                line=_line_of(after, rule),
                message=f"rule {rule} is now {level} in {_POLICY_FILE} (was {old.get(rule, 'on by default')})",
                severity=Severity.ERROR if level == "off" or rule.startswith(config.UNOVERRIDABLE_RULE_PREFIXES) else Severity.WARNING,
            )
        )
    return found


def _added_ignores(compare_branch: str, head: str | None, changes: list[tuple[str, str]]) -> list[Diagnostic]:
    paths = [Path(path) for status, path in changes if status != "D" and path.endswith(".py")]
    added = diffscope.added_lines_by_file(compare_branch, paths, worktree=head is None)
    found: list[Diagnostic] = []
    for path in paths:
        source = _blob(head, path.as_posix()) or ""
        try:
            comments = [t for t in tokenize.generate_tokens(io.StringIO(source).readline) if t.type == tokenize.COMMENT]
        except _SOURCE_PARSE_FAILURES as exc:
            found.append(_not_checked(path.as_posix(), f"cannot tokenize for inline ignores ({exc})"))
            continue
        for tok in comments:
            match = _DIRECTIVE.search(tok.string)
            if match is None or tok.start[0] not in added[path.as_posix()]:
                continue
            reasoned = bool(tok.string[match.end():].strip())
            found.append(
                diagnostic_from_spec(
                    INLINE_IGNORE,
                    file_path=path.as_posix(),
                    line=tok.start[0],
                    message=f"new inline ignore {'with' if reasoned else 'without'} a reason: {match.group(0).strip()}",
                    severity=Severity.INFO if reasoned else None,
                )
            )
    return found


def diagnostics(compare_branch: str | None, *, worktree: bool = False) -> list[Diagnostic]:
    """Whole-tree findings for the diff against ``compare_branch`` (``None`` -> not-checked).

    The diff ends at ``HEAD`` (committed work) or, with ``worktree``, at the working tree
    (uncommitted edits and untracked, not-ignored files too).
    """
    if compare_branch is None:
        # Visible but outside the findings: a full-tree scan has no diff, and a finding here would
        # change every clean scan's result and score. Unchecked is said out loud, never implied clean.
        print(NO_DIFF, file=sys.stderr)
        return []
    base, head = diffscope.merge_base(compare_branch), None if worktree else "HEAD"
    rows = diffscope.git_lines("diff", "--name-status", "--no-renames", diffscope.diff_range(base, worktree=worktree))
    changes = [(row.split("\t", 1)[0][:1], row.split("\t", 1)[1]) for row in rows]
    changes += [("A", path) for path in diffscope.untracked_files()] if worktree else []
    weakened = _weakened_rules(base, head) if any(path == _POLICY_FILE for _, path in changes) else []
    return [*weakened, *_added_ignores(compare_branch, head, changes), *_surface_edits(changes), *_pyproject_edits(base, head, changes)]
