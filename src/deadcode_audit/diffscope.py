"""Shared git / diff-scope primitives for every dead-code tier (repo layout: :mod:`deadcode_audit.layout`).

This is the single source of the merge-base / changed-line computation that all
diff-scoped tiers (Vulture, redundancy, clones, runtime-consumer) use. It collapses
what used to be duplicated between ``dead_code_guard.py`` and ``redundancy_lint.py``
(two copies of ``changed_python_files`` / ``_added_lines_by_file`` reached via a
private cross-import) into one public surface.

Callers should reference these as *qualified* names (``diffscope.added_lines_by_file``)
so a test monkeypatching ``diffscope.<fn>`` is seen at every use site.
"""

from __future__ import annotations

import io
import re
import subprocess
import tarfile
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple

from deadcode_audit import layout

_DIFF_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(?P<start>\d+)(?:,(?P<count>\d+))? @@")


def _git_output(*args: str, strip: bool = True) -> str:
    """Return stdout for a git command executed from the repository root.

    Output is decoded as UTF-8 with replacement (``text=True`` alone would use the locale
    encoding, so a non-UTF-8 environment could raise ``UnicodeDecodeError`` mid-scan). Failures
    raise a :class:`RuntimeError` that carries git's stderr — the exit code alone does not say
    what went wrong.
    """
    completed = subprocess.run(
        ["git", "-c", "core.quotepath=false", *args],
        cwd=layout.REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if completed.returncode != 0 and not (args[0] == "grep" and completed.returncode == 1):
        raise RuntimeError(
            f"git {' '.join(args)} failed with exit code {completed.returncode}: "
            f"{completed.stderr.strip()}"
        )
    return completed.stdout.strip() if strip else completed.stdout


def git_output(*args: str) -> str:
    """Read raw git output, preserving blob whitespace and NUL-delimited paths."""
    return _git_output(*args, strip=False)


def git_lines(*args: str) -> list[str]:
    """Return stdout lines for a git command executed from the repository root."""
    output = _git_output(*args)
    if not output:
        return []
    return output.splitlines()


def _resolve_compare_ref(compare_branch: str) -> str:
    """Resolve a local or remote compare reference."""
    candidates = [compare_branch, f"origin/{compare_branch}"]
    for candidate in candidates:
        result = subprocess.run(
            ["git", "rev-parse", "--verify", candidate],
            cwd=layout.REPO_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if result.returncode == 0:
            return candidate
    raise RuntimeError(f"Unable to resolve compare branch '{compare_branch}'")


def merge_base(compare_branch: str) -> str:
    """Merge base of ``HEAD`` and ``compare_branch``: where both diff modes start."""
    return _git_output("merge-base", "HEAD", _resolve_compare_ref(compare_branch))


def diff_range(base: str, *, worktree: bool) -> str:
    """Revision argument for ``git diff``: ``base..HEAD`` (committed) or ``base`` (vs the working tree)."""
    return base if worktree else f"{base}..HEAD"


@contextmanager
def base_tree(compare_branch: str) -> Iterator[Path]:
    """Extract the merge-base tree into a temporary directory (``git archive``); nothing is written to the repository."""
    archive = subprocess.run(
        ["git", "archive", "--format=tar", merge_base(compare_branch)], cwd=layout.REPO_ROOT, capture_output=True, check=False,
    )
    if archive.returncode != 0:
        raise RuntimeError(f"git archive failed with exit code {archive.returncode}: {archive.stderr.decode(errors='replace').strip()}")
    with tempfile.TemporaryDirectory(prefix="deadcode-base-") as scratch:
        with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
            tar.extractall(scratch, filter="data")
        yield Path(scratch)


def untracked_files() -> list[str]:
    """Untracked files that are not ignored: new work a worktree diff would otherwise miss."""
    return git_lines("ls-files", "--others", "--exclude-standard")


def uncommitted_files() -> list[str]:
    """Tracked files edited since ``HEAD`` plus untracked, not-ignored files: work a ``base..HEAD`` diff cannot see.

    The tool's own trend file (``evals/deadcode/score-history.jsonl``) is excluded: a plain
    terminal scan creates it, and counting it would make every later ``--changed`` run report
    the work as not covered, in a repository that simply is not ignoring our output.
    """
    from .gates.history import HISTORY_PATH

    own_dir = HISTORY_PATH.parent.as_posix() + "/"
    return [p for p in (*git_lines("diff", "--name-only", "HEAD"), *untracked_files()) if not p.startswith(own_dir)]


def changed_files(compare_branch: str, *, suffixes: frozenset[str], worktree: bool = False) -> list[Path]:
    """Return changed tracked sources with the requested syntax suffixes.

    ``worktree`` diffs the merge base against the working tree (uncommitted edits and untracked,
    not-ignored files included) instead of against ``HEAD``; nothing is written to the repository.
    """
    diff_output = _git_output("diff", "--name-only", "--diff-filter=ACMR", diff_range(merge_base(compare_branch), worktree=worktree))
    names = diff_output.splitlines() + (untracked_files() if worktree else [])
    files: list[Path] = []
    for line in names:
        path = Path(line)
        if path.suffix not in suffixes:
            continue
        if not (layout.REPO_ROOT / path).exists():
            continue
        files.append(path)
    return files


def deleted_files(compare_branch: str, *, suffixes: frozenset[str], worktree: bool = False) -> list[Path]:
    """Return tracked sources the diff deleted; unlike :func:`changed_files` they are gone from the tree.

    A file deleted as a whole carries removals that never reach :func:`changed_files` (its filter keeps
    ``ACMR`` and skips paths missing from the tree), so a rule that judges deletions needs them separately.
    """
    diff_output = _git_output("diff", "--name-only", "--diff-filter=D", diff_range(merge_base(compare_branch), worktree=worktree))
    return [Path(line) for line in diff_output.splitlines() if Path(line).suffix in suffixes]


def commit_subject() -> str | None:
    """Subject line of the head commit, or ``None`` outside a repository.

    Used as a *hint* in the finding detail only: measured 2026-11-29 (round 101) the text is written by
    the author, so it must never change a finding's severity — "chore: remove obsolete test" would hide a
    real weakening.
    """
    try:
        subject = _git_output("log", "-1", "--format=%s", "HEAD").strip()
    except RuntimeError:
        return None
    return subject or None


def changed_python_files(compare_branch: str) -> list[Path]:
    """Return changed tracked Python files relative to the compare branch."""
    return changed_files(compare_branch, suffixes=frozenset({".py"}))


def changed_src_python_files(compare_branch: str) -> list[Path]:
    """Return changed runtime ``src`` Python files relative to the compare branch."""
    return [path for path in changed_python_files(compare_branch) if layout.is_runtime_python_path(path)]


def _new_side_lines(diff_text: str, *, count_deletions: bool) -> set[int]:
    lines: set[int] = set()
    for raw_line in diff_text.splitlines():
        match = _DIFF_HUNK_RE.match(raw_line)
        if match is None:
            continue
        start = int(match.group("start"))
        count = 1 if match.group("count") is None else int(match.group("count"))
        if count:
            lines.update(range(start, start + count))
        elif count_deletions:
            lines.update((start, start + 1))
    return lines


def parse_added_lines(diff_text: str) -> set[int]:
    """Return new-side line numbers added or modified in a ``git diff -U0`` patch."""
    return _new_side_lines(diff_text, count_deletions=False)


def parse_touched_lines(diff_text: str) -> set[int]:
    """Like :func:`parse_added_lines`, but a pure deletion marks the surrounding lines ``start``/``start + 1``."""
    return _new_side_lines(diff_text, count_deletions=True)


class Hunk(NamedTuple):
    """One ``git diff -U0`` hunk: the old-side lines it removed and the new-side lines it added from ``start``."""

    removed: list[str]
    start: int
    added: list[str]


def parse_hunks(diff_text: str) -> list[Hunk]:
    """Split a single-file ``git diff -U0`` patch into hunks that keep the text of removed and added lines."""
    hunks: list[Hunk] = []
    for raw_line in diff_text.splitlines():
        match = _DIFF_HUNK_RE.match(raw_line)
        if match is not None:
            hunks.append(Hunk([], int(match.group("start")), []))
        elif hunks and raw_line[:1] == "-":
            hunks[-1].removed.append(raw_line[1:])
        elif hunks and raw_line[:1] == "+":
            hunks[-1].added.append(raw_line[1:])
    return hunks


def hunks_for_file(compare_branch: str, path: Path, *, worktree: bool = False) -> list[Hunk]:
    """Hunks of ``path`` against the merge base (an untracked file in ``worktree`` mode is one all-added hunk)."""
    if worktree and path.as_posix() in untracked_files():
        return [Hunk([], 1, layout.read_text(path).splitlines())]
    return parse_hunks(_git_output("diff", "-U0", diff_range(merge_base(compare_branch), worktree=worktree), "--", path.as_posix(), strip=False))


def added_lines_by_file(compare_branch: str, paths: list[Path], *, worktree: bool = False) -> dict[str, set[int]]:
    """Map each changed file to the set of new-side lines it added or modified.

    With ``worktree`` the lines are counted against the working tree; an untracked file is all added.
    """
    revision = diff_range(merge_base(compare_branch), worktree=worktree)
    untracked = set(untracked_files()) if worktree else set()
    changed_lines_by_file: dict[str, set[int]] = {}
    for path in paths:
        if path.as_posix() in untracked:
            changed_lines_by_file[path.as_posix()] = set(range(1, len(layout.read_text(path).splitlines()) + 1))
            continue
        diff_text = _git_output("diff", "-U0", revision, "--", path.as_posix())
        changed_lines_by_file[path.as_posix()] = parse_added_lines(diff_text)
    return changed_lines_by_file
