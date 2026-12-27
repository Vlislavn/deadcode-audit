# Changelog

## [Unreleased]

### Added

- `sabotage/removed-test` stays silent when every program the deleted test file names, by path or import, is deleted by the same diff. A test of a program that is still there is reported whatever else the diff deletes. So is a test whose function moved to another file or lives in the package itself; a move the test reached some other way than `from m import f` is noted for information.
- `reachability/unread-result` (info) in `scan`: a function returns several values and the repository has no reader for one of them. Names the place, not the lines; with `--changed`, only places the change added. Costs no points. What it misses and how it was measured: [docs/UNREAD_RESULT.md](docs/UNREAD_RESULT.md).
- `vulture-changed` without Vulture installed says which extra to install.
- `sabotage/broken-import` (`removed-still-referenced`, `added-missing-module`, error): a symbol or module removed while other modules still import it, or an added first-party import that does not resolve. Submodule imports and re-exports are understood; the rules read paths against the repository root, not the working directory. `ruff` reports neither; `mypy` reports them inside a full type-check.
- `code-quality/cognitive-complexity` (info, over 25): SonarSource cognitive complexity — the cumulative view that `deep-nesting` alone misses. Never counted as a warning.
- `sabotage/*` stay a pointer, not a verdict: `removed-test` also sees a test file deleted as a whole, and drops to info when the deleted file's header names an existing successor; `test-weakened` drops to info for a fixture move (parameters gained, no assertion lost). The commit subject is only quoted in the finding detail and never changes a level — the author writes it.

- `sabotage/removed-test` (warning): a `def test_...` deleted by the diff while the symbol its body called is still defined outside tests. Measured on 40 hand-labelled real commits, after an independent re-read corrected 5 of 8 first-round "weakenings" (a deleted test counts only when the tested code survives): catches 2 of 3 true weakenings, precision 2/8, no false finding on the 20 holdout commits — a hint for the report, not a gate (an automatic gate was measured and rejected: 6 innocent commits blocked).
- `sabotage/test-weakened` (error/warning): a test edit that weakens the check — `assert` of a constant, `skip`/`xfail` without a reason, an exception swallowed around an assertion, a loosened tolerance — reported with file:line; a refined expectation or a skip with a reason is not reported. `protected-surface/*` and `sabotage/*` cannot be switched off from the audited repo's `.deadcode.yml`.
- `scan --worktree` / `ci --worktree`: the merge base of `--compare-branch` and `HEAD` is diffed against the working tree, so uncommitted edits and new non-ignored files count without a commit.
- `protected-surface/{check-disabled,inline-ignore,edited}` (error/warning/info): a rule switched off or lowered, an inline ignore added, or a test/CI/lockfile/`.deadcode.yml` touched in the diff.
- `ml/results-vs-runs` (warning): a run artifact (`runs/`, `logs/`, `outputs/`, `results/`) with no row in the results summary, or a summary row without a run. When nothing can be compared the scan says so in the new `notChecked` JSON array / `NOT CHECKED:` terminal lines — not a finding, score and exit code unchanged.

### Changed

- Thresholds: `function-too-long` 80 → 40 logical lines, `deep-nesting` 5 → 4 (11 of 12 planted cases found instead of 6; the audit's own tree now reports 36 instead of 4 complexity findings before it was cleaned).
- Overlaps pass 2: embeddings need only 12 tokens and an absolute cosine floor of 0.80 (53 pairs instead of 468 on 40 planted clones, 37 of 40 found instead of 28).
- Sabotage detectors live in `detectors/sabotage/`; shared AST helpers (`decorator_names`, `string_constant`, `call_name`) in `framework.py`.
- `ml/results-vs-runs` compares only paths declared in `.deadcode-ml-results.json`; guessing from directory names produced 120 527 false findings on a real research repository.
- Diff modes (`--changed`, `--worktree`) report the delta against a full scan of the base tree, not findings that merely sit on changed lines: deleting the only caller of a symbol now surfaces as a finding in the untouched file. Cost: two scans (measured 46 s -> 18 s after building the import graph once per scan, on 543 files).
- A diff scan on a dirty tree without `--worktree` no longer reports `Healthy`: the result carries `incomplete`/`uncovered` and `ci` exits 3.

### Changed
- `overlaps`: pass 2 (embeddings) is now opt-in (`--embed`); pairs whose bodies touch SQL/HTTP/argparse/`await`, and JS/TS pass-1 pairs, are demoted (hidden, listed by `--all`, JSON `demoted`/`pairs_demoted_hidden`). On a 161-pair labelled corpus (`evals/overlaps/`, model-labelled, one repo) rows 161→55, precision 0.18→0.47, recall 29→26 of 29.

### Added
- `cycles`: each cycle lists its ties (import edges, cost = distinct imported names) with the `cheapest cut` and shortest circle; `allowed_cycles` entries now cover any subset cycle; advisory `kind: package` cycles between sibling packages. Hard cycles take their cut/circle from top-level (blocking) edges only; `--json` gains `unparsed` and a run that skipped unparseable files no longer claims a clean result. Logic ported from deslop-please (MIT).
- `architecture/shallow-module` and `architecture/wide-directory` (warnings, `scan`/`ci`): functions-only shallow-interface rule (outside use is resolved to the defining module and must be a real use, not an import) and >15-member directories, with a committed oracle in `examples/architecture-fixture/`.
- Added `reachability/duplicate-constant` (warning): the same module-level string constant (≥10 chars, not a dotted import path or dunder, not in `__all__`) assigned in 2+ runtime modules is reported, naming the module the others import (transitively) as its owner.
- `growth --hotspots [--base BASE] [--head HEAD] [--top N] [files...]`: read-only ranking of non-test Python and JS/JSX files by non-merge commits touching them x lines x max complexity (ruff C901 for Python, the pinned Oxlint `complexity` rule for JS; each row names the file's most complex function and its length; a language's complexity columns omitted with a note when its tool is unavailable). Whole history of HEAD unless --base is given. Skill smell D8; no new command, no writes.
- Added advisory rule `code-quality/query-with-effects` (complexity detector): query-named functions (get_/is_/has_/can_/find_/read_/check_/list_/load_) that write (INSERT/UPDATE/DELETE/REPLACE execute, commit, file write/unlink, HTTP post/put/delete/patch, record_/save_/persist_/append_/insert_/write_*_atomic/atomic_write/write_json*/dump_json calls or callbacks) are flagged; get_or_*/*_or_compute*/ensure_* exempt.
- `mutation` extra pins `pytest>=8,<9.2` (mutmut 3.7.0 breaks with pytest 9.2: `Function` has no `_nodeid`).
- `run-mutmut-changed --only-touched-functions` (default off): mutate only functions whose lines the diff touched, so the kill rate covers those mutants only. Module/class-level-only changes mutate nothing (reported on stderr); added files and dirty files mutate whole.
- `stub-sensitivity`: advisory audit stubbing each function body (`return None`/`raise`) in a scratch copy; lists functions no covering test detects. Red baseline exits 2; target tree untouched. Finds functions no covering test notices crashing/failing, not weak assertions; generators skipped; import-time-only functions are 'not covered'. Per-stub RSS cap (max 2 GiB, 4x baseline) => detected_by 'memory'; BOM sources accepted and restored byte-exact.
- `overlaps`: function embeddings persist in SQLite under `$XDG_CACHE_HOME/deadcode-audit` (vectors only, keyed by source hash and pinned model/tokenizer/library identity); unchanged functions are not re-encoded. Unpinnable models or cache failures compute normally.
- `growth --base BASE --head HEAD`: size and churn of changed non-test Python files, ported from agent-skills. JSON includes counts, deltas, exclusions and AST-unknown locators. No model, checkout, score change or new blocking threshold.
- Mixed Python/JS/TS scan/CI and function overlaps with exact source identities (`javascript` extra; Oxlint 1.90.0, Tree-sitter 0.25.2 pinned to avoid reproduced 0.26.0 native corruption). Python-only results unchanged; no JS dead-export/Markdown/mutation claim.
- Overlaps skip strict same-file JS/TS ancestor/descendant source-span pairs and compare within one language pool; siblings, cross-file pairs and embedding inputs are kept.
- Optional `javascript/duplicate-code` (warning) in `scan`/`ci`: with a pinned local jscpd 5.4.3 (`DEADCODE_JSCPD`, MIT, invoked not vendored) one finding per cluster of exact JS/JSX token clones (≥50 tokens, ≥5 lines, tests excluded). Skipped with one stderr note when jscpd is absent or another version; Oxlint checks unchanged.

### Changed
- Internal restructure (no behaviour or CLI change): `deadcode_audit` modules grouped into `structure/`, `overlap/`, `js/` and `gates/` subpackages; `diffscope` split into git primitives (`diffscope`) and repo layout (`layout`); `suppress`/`_mask` folded into `framework`; `reachability` split into `resolver` + gate; the self-scan is now free of architecture and file-too-large findings. Top-level `from deadcode_audit import ...` names are unchanged; deep imports such as `deadcode_audit.cycles` moved (e.g. `deadcode_audit.structure.cycles`).

### Fixed
- `sabotage/removed-test` no longer treats a renamed simple assertion in the same file and unchanged context as a lost check. A different assertion still does not count as a replacement.
- `sabotage/removed-test` reads HEAD for `--changed` and includes new, non-ignored Python files with `--worktree`. It distinguishes simple replacement assertions from unrelated additions, follows direct calls through re-exports, and suggests where to compare calls after a move.
- `sabotage/removed-test`: a healthy test file without `test…` functions is no longer reported as "does not parse"; when an edit removes every test from a file that still parses, the removed tests are reported.
- `ai-slop/redundant-try-catch`: a bare `raise` handler followed by a later handler that could catch the same error (bare/`Exception`/builtin supertype, or unresolvable) shields it and is no longer reported.
- `reachability-scan`/`scan` honor `project.vulture_whitelist` (names in it are consumed, as for Vulture). Vulture ignores pydantic `model_config`/`model_fields` by default.
- `hardcoded-secret`: a `*_token`-named constant holding a lowercase kebab/dotted label of 2-5 letter-only words (e.g. `"triage-approved"`) is no longer flagged; strong name parts (password/secret/api_key/...) and known credential shapes are unaffected.
- `overlaps`: any exception while loading/running the pass-2 model (e.g. transformers 5.x `all_tied_weights_keys`) warns once, naming the cause, and falls back to pass 1. A JS/TS file that does not parse is skipped with a warning instead of aborting the run; bare `&` in JSX text (rejected by both grammars) now parses. Python methods and their nested closures are no longer reported as overlaps.

### Changed
- `cycles`: `if TYPE_CHECKING:` imports are no longer edges. Cycles that exist only through a function-local import are SOFT (listed in their own section/`kind: soft`, never block); only HARD cycles exit 1. JSON gains `kind`. `--strict-lazy` restores lazy edges as hard.
- Isolate every native pytest pass/fork in a private cleaned scratch tree. Bound mutation tests with configurable pytest-timeout safety (default 5s, max 60s); keep harness-health counters strict and preserve explicit native budgets.
- Skip comment-only mutation work only after strict merge-base AST equivalence; retain added files, defaults, decorators, annotations and all real code changes, with an explicit no-op receipt.
- Preserve IVAI's security command and dynamic-import authorization checks alongside standalone assertion and fail-fast rules.
- Use native mutmut 3.7 configuration while retaining failed-baseline rejection, test-pass isolation, source/process identity, macOS proxy safety and tracked-child reaping.
- Port updated CLI/native-owner regression contracts; keep repository mutation assets and roots configurable. Repository import roots no longer evict virtual-environment dependencies.
- Permit Transformers 5.x so consuming repositories can retain their patched dependency constraints.
- Remove an overwritten partial detector definition that broke the package's native lint gate; add a duplicate-definition regression contract.
- `deadcode overlaps` is now two-pass by default: pass 1 deterministic struct+API (unchanged), pass 2 CodeSage-small-v2 (pinned revision, embed-only) adds type-4 candidates as `embed_pairs`. Falls back to pass 1 with one warning when the model or extras are missing; `--no-embed` skips pass 2.
- `overlaps` skips call-site pairs (a function and a caller that is only glue around it: its own body minus the invoking statement is below `--min-tokens`; JS/TS incl. JSX components and import aliases, Python via ast) and now excludes test files (`*.test.js(x)`, `*.testkit.js(x)`, `testSetup.js`, `__tests__/`, `tests/`) even for explicit paths.
- `overlaps` pass 2 (Python and JS/TS): a second embedding of identifier-blind text (every identifier, property and called name renamed v0,v1,… per function by first appearance; literals kept) keeps a candidate only if its blind cosine is >= the median blind cosine over the candidate list. A function and its call site stop matching on the shared callee name; on the 232-file JS frontend corpus it drops 17 of 21 hand-labeled false positives and keeps all 9 real findings; adds ~1 embedding pass of time. Recall in the tail of the list is unmeasured. Evaluation-only switch: `DEADCODE_NO_BLIND=1`; the embedding cache is keyed by the text transform.
- `growth --hotspots` also treats `*.testkit.js(x)` as test files (shared `javascript.is_js_test_file`).

### Removed
- `--embed` and `--embed-topk` (the hybrid and two-stage scoring did not pass the q162 rule).
