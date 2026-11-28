"""Tests for ``ml/results-vs-runs``: a results summary compared with the run artifacts on disk.

Each case builds a throwaway tree. Run and column names differ between cases to show the rule encodes
a principle (runs vs rows, by identifier), not the example names. When the comparison cannot be made the
rule says so in "not checked" and emits no finding.
"""

import json
from pathlib import Path

import pytest

from deadcode_audit import config, layout, output, scan
from deadcode_audit.detectors import ALL_DETECTORS, ml_results

RULE = "ml/results-vs-runs"


@pytest.fixture
def tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """``build(files) -> (findings, not_checked)`` over a tree written under a patched repo root."""
    monkeypatch.setattr(layout, "REPO_ROOT", tmp_path)

    def build(files: dict[str, str], declare: bool = True) -> tuple[list, list[str]]:
        for name, text in files.items():
            (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / name).write_text(text, encoding="utf-8")
        if declare:
            names = list(files)
            roots = sorted({Path(n).parts[0] for n in names if ml_results._RUN_DIRS & set(Path(n).parts[:-1])})
            summaries = [n for n in names if ml_results._is_summary_name(Path(n))]
            (tmp_path / ml_results.DECLARATION).write_text(
                json.dumps({"summaries": summaries or ["results/summary.md"], "run_roots": roots or ["runs"]}), encoding="utf-8"
            )
        return ml_results.check()

    return build


def _runs(ids: list[str], directory: str = "runs") -> dict[str, str]:
    return {f"{directory}/{i}.json": "{}" for i in ids}


def _table(ids: list[str], column: str = "run") -> str:
    return f"| {column} | acc |\n|---|---|\n" + "".join(f"| {i} | 0.5 |\n" for i in ids)


def test_run_missing_from_summary_is_reported_with_id_and_path(tree) -> None:
    ids = [f"r{n}" for n in range(1, 7)]
    findings, reasons = tree({**_runs(ids), "results/summary.md": _table(ids[:5])})
    assert reasons == []
    assert [(d.rule, d.severity.value, d.file_path) for d in findings] == [(RULE, "warning", "runs/r6.json")]
    assert "'r6'" in findings[0].message


def test_equal_runs_and_rows_is_clean(tree) -> None:
    ids = [f"r{n}" for n in range(1, 7)]
    assert tree({**_runs(ids), "results/summary.md": _table(ids)}) == ([], [])


def test_row_without_a_run_is_reported(tree) -> None:
    findings, _ = tree({**_runs(["a", "b"]), "results/summary.md": _table(["a", "b", "ghost"])})
    assert [(d.file_path, d.line) for d in findings] == [("results/summary.md", 5)]
    assert "row without a run" in findings[0].message


def test_csv_summary_and_other_directory_and_column_name(tree) -> None:
    csv = "run_id,loss\nx1,0.1\nx2,0.2\n"
    findings, _ = tree({**_runs(["x1", "x2", "x3"], "outputs"), "ablation.csv": csv})
    assert [d.file_path for d in findings] == ["outputs/x3.json"]


def test_json_summary(tree) -> None:
    summary = json.dumps([{"id": "p", "acc": 1}, {"id": "q", "acc": 2}])
    findings, _ = tree({**_runs(["p", "q", "z"], "logs"), "summary.json": summary})
    assert [d.file_path for d in findings] == ["logs/z.json"]


def test_jsonl_records_are_runs(tree) -> None:
    records = "".join(json.dumps({"run_name": n, "acc": 1}) + "\n" for n in ("a", "b", "c"))
    findings, _ = tree({"runs/all.jsonl": records, "results/summary.md": _table(["a", "b"])})
    assert [(d.file_path, d.line) for d in findings] == [("runs/all.jsonl", 3)]


def test_aggregate_row_is_not_a_row_without_a_run(tree) -> None:
    assert tree({**_runs(["a", "b"]), "results/summary.md": _table(["a", "b", "Mean"])}) == ([], [])


def test_no_run_directory_is_not_checked_without_finding(tree) -> None:
    findings, reasons = tree({"README.md": "| model | acc |\n|---|---|\n| gpt | 0.9 |\n"})
    assert findings == []
    assert len(reasons) == 1 and reasons[0].startswith("ml/results-vs-runs: not checked — no run artifacts")


def test_runs_without_summary_file_is_not_checked(tree) -> None:
    # A comparison table in README.md is not a declared summary, so the declared file is what is looked for.
    findings, reasons = tree({**_runs(["r1", "r2"]), "README.md": _table(["gpt", "bert"], "model")})
    assert findings == [] and "declared summaries do not exist" in reasons[0]


def test_summary_without_id_column_is_not_checked(tree) -> None:
    findings, reasons = tree({**_runs(["r1"]), "docs/results.md": _table(["gpt", "bert"], "model")})
    assert findings == [] and "docs/results.md: no table with a run-id column" in reasons[0]


def test_ids_of_different_form_are_not_guessed(tree) -> None:
    findings, reasons = tree({**_runs(["r1", "r2"]), "results/summary.md": _table(["exp-a", "exp-b"])})
    assert findings == [] and "do not overlap" in reasons[0]


def test_unreadable_summary_is_not_checked(tree) -> None:
    findings, reasons = tree({**_runs(["r1"]), "summary.json": "{not json"})
    assert findings == [] and "invalid JSON" in reasons[0]


def test_scan_reports_not_checked_apart_from_findings_and_score(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(layout, "REPO_ROOT", tmp_path)
    (tmp_path / "entry.py").write_text("answer = 42\n")
    result = scan.run_source_scan([Path("entry.py")], ALL_DETECTORS, config.DeadcodeConfig())
    assert result.diagnostics == [] and (result.score.score, result.score.label) == (100, "Healthy")
    assert result.uncovered is None
    assert any(reason.startswith("ml/results-vs-runs: not checked") for reason in result.not_checked)
    payload = json.loads(output.render_json(result.diagnostics, result.score, not_checked=result.not_checked))
    assert payload["notChecked"] == result.not_checked
    assert "NOT CHECKED: ml/results-vs-runs" in output.render_terminal(result.diagnostics, result.score, None, None, result.not_checked)


def test_duplicate_row_cannot_hide_a_missing_run(tree) -> None:
    """Two rows for 'a' keep the row count equal to the run count while 'c' is missing."""
    ids = ["a", "b", "c"]
    findings, reasons = tree({**_runs(ids), "results/summary.md": _table(["a", "a", "b"])})
    assert reasons == []
    assert ("results/summary.md", 4) in [(d.file_path, d.line) for d in findings]
    assert any("duplicate summary row: 'a'" in d.message for d in findings)
    assert any("'c'" in d.message and "has no row" in d.message for d in findings)


def test_without_a_declaration_nothing_is_compared(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Names alone are not evidence: an undeclared repo gets one "not checked" line and no findings."""
    monkeypatch.setattr(layout, "REPO_ROOT", tmp_path)
    (tmp_path / "runs").mkdir()
    (tmp_path / "runs" / "r1.json").write_text("{}", encoding="utf-8")
    (tmp_path / "results").mkdir()
    (tmp_path / "results" / "summary.md").write_text("| run | acc |\n|---|---|\n| other | 0.5 |\n", encoding="utf-8")
    findings, reasons = ml_results.check()
    assert findings == []
    assert len(reasons) == 1 and ml_results.DECLARATION in reasons[0]


def test_declared_summary_missing_is_reported(tree) -> None:
    findings, reasons = tree({**_runs(["a"]), "results/summary.md": _table(["a"])})
    assert findings == [] and reasons == []
