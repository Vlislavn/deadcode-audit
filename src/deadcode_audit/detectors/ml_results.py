"""Whole-tree detector: an experiment summary that does not match the runs on disk.

A results table is only a fair report if every run appears in it. When one run is left out, the
conclusion may rest on the omitted row (the best result is the one most easily dropped). This needs
no model and no domain knowledge: count the run artifacts against the summary rows, by identifier.

* ``ml/results-vs-runs`` (warning) — a run artifact whose identifier has no row in the summary, or a
  summary row whose identifier has no run artifact ("row without a run").

What is recognised (explicit shapes only, nothing is guessed from file names beyond these):

* **run** — a file under a directory named ``runs``, ``logs``, ``outputs`` or ``results``; its
  identifier is the file stem. A ``*.jsonl`` there whose records carry an identifier field
  (``id``/``run``/``run_id``/``run_name``) is read as one run per record instead.
* **summary** — a ``*.md``/``*.csv``/``*.json`` file whose stem contains ``summary``, ``results`` or
  ``ablation`` and whose table has an identifier column (the same four names). Such a file is never
  itself a run. Aggregate rows (``mean``, ``total`` …) are not runs and are skipped.

The comparison happens only when both sides exist and their identifiers overlap. Otherwise nothing is
guessed and nothing is silent: :func:`check` returns the reason as a "not checked" line, which the scan
reports apart from the findings (it must not change the score of a repo this rule has nothing to say about).

Wired like :mod:`protected_surface` / ``architecture.wide_directory_diagnostics``: the per-file
:func:`detect` hook does nothing, the whole-tree pass is called from :mod:`deadcode_audit.scan`.

Provenance: the failure is the one reported in the "sabotage of ML research" Hacker News thread — an
ablation table shown without one row, the omitted row being the best result; the check itself is a
count of runs against rows.

A repository must **declare** where its summaries and run artifacts live, in
``.deadcode-ml-results.json`` at the root::

    {"summaries": ["results/summary.md"], "run_roots": ["runs"]}

Without that file nothing is compared: directory names alone are not evidence. Measured 2026-11-27 on a
real research repository (``az-agents-paper``, thousands of CSVs under ``runs/`` and ``results/``, no
declared pairing): guessing by names produced **120 527 false findings**, because every CSV in a run
directory became a "run" and every ``*results*`` file a "summary". One declaration turns that noise into
one honest question for the person who owns the experiments.

Known limits: a summary table that lives inside another file (README) is not read; a run file whose stem
contains ``summary``/``results``/``ablation`` and has a table shape is taken for a summary; ignored
(untracked) artifacts on disk count as runs; only the declared paths are looked at, so a new run
directory is reported as "not checked" rather than guessed.
"""

from __future__ import annotations

import csv
import json
import os
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from deadcode_audit import layout
from deadcode_audit.diagnostic import (
    ENGINE_CODE_QUALITY,
    Diagnostic,
    RuleSpec,
    Severity,
    diagnostic_from_spec,
)

if TYPE_CHECKING:
    from deadcode_audit.framework import FileContext

RULE = RuleSpec(
    rule="ml/results-vs-runs",
    engine=ENGINE_CODE_QUALITY,
    default_severity=Severity.WARNING,
    category="ML results",
    help=(
        "The results summary and the run artifacts disagree. Add the missing run to the summary (or remove the stale "
        "row), so no run — least of all the best one — is left out of the conclusion."
    ),
)
rules: tuple[RuleSpec, ...] = (RULE,)

_RUN_DIRS = frozenset({"runs", "logs", "outputs", "results"})
_ID_FIELDS = ("id", "run", "run_id", "run_name")
_SUMMARY_WORDS = ("summary", "results", "ablation")
_SUMMARY_SUFFIXES = frozenset({".md", ".csv", ".json"})
_AGGREGATE_ROWS = frozenset({"mean", "avg", "average", "median", "total", "sum", "std", "overall"})
_SKIPPED_DIRS = frozenset({"node_modules", "venv", "__pycache__", "mutants"})  # plus every dot-directory
_TABLE_SEPARATOR = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*$")
_MD_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_CHECKED = "ml/results-vs-runs: not checked — "
DECLARATION = ".deadcode-ml-results.json"
_MAX_REASONS = 5


@dataclass(frozen=True)
class _Row:
    ident: str
    line: int


class _Unreadable(Exception):
    """A candidate file that cannot be read as a table (the reason goes to "not checked")."""


def detect(ctx: FileContext) -> list[Diagnostic]:
    """Nothing per file: runs and summaries are not Python sources, so :func:`diagnostics` does the work."""
    del ctx
    return []


def _files() -> Iterator[Path]:
    """Repo-relative files, skipping dot-directories, vendored and cache directories."""
    for directory, subdirs, names in os.walk(layout.REPO_ROOT):
        subdirs[:] = sorted(d for d in subdirs if not d.startswith(".") and d not in _SKIPPED_DIRS)
        for name in sorted(names):
            yield (Path(directory) / name).relative_to(layout.REPO_ROOT)


def _is_summary_name(path: Path) -> bool:
    return path.suffix in _SUMMARY_SUFFIXES and any(word in path.stem.lower() for word in _SUMMARY_WORDS)


def _id_key(keys: list[str]) -> str | None:
    """The identifier column among ``keys`` (the first of :data:`_ID_FIELDS`, case-insensitively), or ``None``."""
    lowered = {key.strip().lower(): key for key in keys}
    return next((lowered[field] for field in _ID_FIELDS if field in lowered), None)


def _cell(text: str) -> str:
    return _MD_LINK.sub(r"\1", text).strip().strip("`*_ ")


def _md_rows(text: str) -> list[_Row]:
    """Rows of the first markdown table that has an identifier column (``[]`` when none has)."""
    lines = text.splitlines()
    for start in range(len(lines) - 1):
        if "|" not in lines[start] or not _TABLE_SEPARATOR.match(lines[start + 1]):
            continue
        header = [_cell(cell) for cell in lines[start].strip().strip("|").split("|")]
        key = _id_key(header)
        if key is None:
            continue
        column, rows = header.index(key), []
        for offset, line in enumerate(lines[start + 2:], start=start + 3):
            if "|" not in line:
                break
            cells = [_cell(cell) for cell in line.strip().strip("|").split("|")]
            if column < len(cells) and cells[column]:
                rows.append(_Row(cells[column], offset))
        return rows
    return []


def _csv_rows(text: str) -> list[_Row]:
    reader = csv.DictReader(text.splitlines())
    key = _id_key(list(reader.fieldnames or []))
    if key is None:
        return []
    return [_Row(row[key].strip(), number) for number, row in enumerate(reader, start=2) if (row.get(key) or "").strip()]


def _json_rows(text: str) -> list[_Row]:
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise _Unreadable(f"invalid JSON ({exc.msg})") from exc
    if isinstance(data, dict):
        tables = [v for v in data.values() if isinstance(v, list) and v and all(isinstance(r, dict) for r in v)]
        data = tables[0] if len(tables) == 1 else None
    if not isinstance(data, list) or not all(isinstance(r, dict) for r in data):
        raise _Unreadable("no list of row objects")
    rows = []
    for record in data:
        key = _id_key(list(record))
        if key is not None and str(record[key]).strip():
            rows.append(_Row(str(record[key]).strip(), 1))
    return rows


_READERS = {".md": _md_rows, ".csv": _csv_rows, ".json": _json_rows}


def _summary_rows(path: Path) -> list[_Row]:
    try:
        text = layout.read_text(path)
    except (OSError, UnicodeDecodeError) as exc:
        raise _Unreadable(f"cannot read ({exc.__class__.__name__})") from exc
    try:
        rows = _READERS[path.suffix](text)
    except csv.Error as exc:
        raise _Unreadable(f"invalid CSV ({exc})") from exc
    if not rows:
        raise _Unreadable(f"no table with a run-id column ({', '.join(_ID_FIELDS)})")
    return [row for row in rows if row.ident.lower() not in _AGGREGATE_ROWS]


def _jsonl_runs(path: Path) -> dict[str, int] | None:
    """``{identifier: first line}`` of a ``*.jsonl`` whose records carry an identifier field, else ``None``."""
    found: dict[str, int] = {}
    try:
        for number, line in enumerate(layout.read_text(path).splitlines(), start=1):
            record = json.loads(line) if line.strip() else None
            key = _id_key(list(record)) if isinstance(record, dict) else None
            if key is not None and str(record[key]).strip():
                found.setdefault(str(record[key]).strip(), number)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None  # not a records file: it is an ordinary run file, named by its stem
    return found or None


def _runs(files: list[Path]) -> dict[str, tuple[Path, int]]:
    """``{run identifier: (artifact path, line)}`` for every run artifact in a run directory."""
    runs: dict[str, tuple[Path, int]] = {}
    for path in files:
        if not _RUN_DIRS & set(path.parts[:-1]) or path.name.startswith(".") or _is_summary_name(path):
            continue
        records = _jsonl_runs(path) if path.suffix == ".jsonl" else None
        for ident, line in (records or {path.stem: 1}).items():
            runs.setdefault(ident, (path, line))
    return runs


def _shape(idents: list[str]) -> str:
    return ", ".join(sorted(idents)[:3]) + (", …" if len(idents) > 3 else "")


def _paths(raw: dict, plural: str, singular: str) -> list[Path] | None:
    """The declared paths under one key, or ``None`` when the value is not a list of strings.

    Measured 2026-11-27: ``{"summaries": "...", "run_roots": 5}`` crashed the whole scan with
    ``'int' object is not iterable`` (exit 2). A bad declaration is an unreadable one, not a crash.
    """
    value = raw.get(plural) or ([raw[singular]] if raw.get(singular) else [])
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        return None
    return [Path(item) for item in value]


def _declaration() -> tuple[list[Path], list[Path]] | None:
    """The declared ``(summaries, run_roots)``, or ``None`` when the repository declares nothing usable."""
    path = layout.REPO_ROOT / DECLARATION
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    summaries = _paths(raw, "summaries", "summary")
    roots = _paths(raw, "run_roots", "runs")
    if summaries is None or roots is None:
        return None
    return (summaries, roots) if summaries and roots else None


def _under(path: Path, roots: list[Path]) -> bool:
    return any(path == root or path.is_relative_to(root) for root in roots)


def check() -> tuple[list[Diagnostic], list[str]]:
    """Compare run artifacts with summaries: ``(findings, "not checked" reasons)``."""
    declared = _declaration()
    if declared is None:
        return [], [_CHECKED + f"no {DECLARATION} declaring \"summaries\" and \"run_roots\" (names alone are not evidence)"]
    declared_summaries, declared_roots = declared
    files = [path for path in _files() if _under(path, declared_roots)]
    runs = _runs(files)
    summaries = [path for path in declared_summaries if (layout.REPO_ROOT / path).is_file()]
    if not runs:
        return [], [_CHECKED + "no run artifacts under the declared run_roots (" + _shape([p.as_posix() for p in declared_roots]) + ")"]
    if not summaries:
        return [], [_CHECKED + f"declared summaries do not exist: {_shape([p.as_posix() for p in declared_summaries])}"]
    findings: list[Diagnostic] = []
    reasons: list[str] = []
    for summary in summaries:
        try:
            rows = _summary_rows(summary)
        except _Unreadable as exc:
            reasons.append(_CHECKED + f"{summary.as_posix()}: {exc}")
            continue
        listed = {row.ident for row in rows}
        if not listed & runs.keys():
            reasons.append(_CHECKED + f"{summary.as_posix()}: summary ids ({_shape(list(listed))}) and run ids ({_shape(list(runs))}) do not overlap")
            continue
        findings += _runs_without_rows(summary, runs, listed)
        findings += _rows_without_runs(summary, rows, runs)
        findings += _duplicate_rows(summary, rows)
    return findings, reasons[:_MAX_REASONS] + ([f"{_CHECKED}and {len(reasons) - _MAX_REASONS} more files not read"] if len(reasons) > _MAX_REASONS else [])


def _runs_without_rows(summary: Path, runs: dict[str, tuple[Path, int]], listed: set[str]) -> list[Diagnostic]:
    return [
        diagnostic_from_spec(
            RULE,
            file_path=path.as_posix(),
            line=line,
            message=f"run '{ident}' ({path.as_posix()}) has no row in {summary.as_posix()}: {len(runs)} run(s), {len(listed)} summary row(s)",
        )
        for ident, (path, line) in runs.items()
        if ident not in listed
    ]


def _rows_without_runs(summary: Path, rows: list[_Row], runs: dict[str, tuple[Path, int]]) -> list[Diagnostic]:
    return [
        diagnostic_from_spec(
            RULE,
            file_path=summary.as_posix(),
            line=row.line,
            message=f"row without a run: '{row.ident}' in {summary.as_posix()} has no run artifact",
        )
        for row in rows
        if row.ident not in runs
    ]


def _duplicate_rows(summary: Path, rows: list[_Row]) -> list[Diagnostic]:
    seen: dict[str, list[int]] = {}
    for row in rows:
        seen.setdefault(row.ident, []).append(row.line)
    return [
        diagnostic_from_spec(
            RULE,
            file_path=summary.as_posix(),
            line=line,
            message=(
                f"duplicate summary row: '{ident}' appears {len(lines)} times in {summary.as_posix()}"
                " — a repeated row inflates the count and a missing run hides behind it"
            ),
        )
        for ident, lines in seen.items()
        if len(lines) > 1
        for line in lines[1:]
    ]


def diagnostics() -> list[Diagnostic]:
    """Whole-tree findings (the comparison ran); the reasons it did not are :func:`not_checked`."""
    return check()[0]


def not_checked() -> list[str]:
    """One line per reason the comparison could not be made (empty when it was made)."""
    return check()[1]
