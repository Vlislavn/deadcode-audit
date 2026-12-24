# deadcode-audit

Quality, dead-code, import-cycle, duplication and mutation checks for a target repository, for Python and (optionally) JavaScript/TypeScript.
The target repository supplies paths and policy, not scanner code.

## Start

Requires Python 3.11+ and Git.

```sh
# In this checkout:
uv sync --extra vulture
# In the repository to audit:
/path/to/deadcode-audit/.venv/bin/deadcode scan
```

The target is the current directory, or `DEADCODE_REPO_ROOT`. `python -m deadcode_audit` is the same entry point; Python API: `from deadcode_audit import config, scan`.
Alternative install: `uv pip install 'deadcode-audit @ git+https://github.com/Vlislavn/deadcode-audit.git@<commit>'` — pin a commit; private repositories need GitHub access, and no credentials belong in configuration.

## Configure

Without configuration, existing `src/` and `scripts/` directories are scanned; otherwise the current tree. Tests, virtual environments, Git metadata, node_modules and mutation workspaces are always excluded.
For nested layouts, commit `.deadcode.yml` (paths relative to the target; missing roots and malformed configuration fail visibly):

```yaml
project:
  source_roots: [tools, plans/scripts]
  import_roots: [tools/production, '.']
  test_roots: [tests, tools/tests]
  mutation_roots: [tools/production]
  mutation_also_copy: [tests]
  mutation_test_map:
    tools/production: [tests]
```

`import_roots` identifies Python import bases; configure each separate application if necessary.
Rules, scoring, exclusions, accepted cycles and CI thresholds go in the same file; `deadcode rules` lists rule IDs. Optional `vulture_whitelist` is a list of target-owned files; names in them count as used for both Vulture and `reachability-scan`/`scan`. See `examples/monorepo/` for the migration policy.

## Commands

| Goal | Command |
|---|---|
| Findings and score | `deadcode scan [paths...] [--json]` — Python plus JS/TS (`javascript` extra + Oxlint); advisory `code-quality/query-with-effects` flags query-named functions that write |
| Enforce quality policy | `deadcode ci --json` — exit 1 on errors or score below threshold |
| Security and swallowed errors | `deadcode security [paths...]` — fail-closed, independent of configurable rule severity |
| Unused public symbols | `deadcode reachability-scan --json` — advisory; also `reachability/duplicate-constant` (same module-level string constant in 2+ modules) |
| Results without a reader | `deadcode scan` — `reachability/unread-result` (info): a function returns several values and the repository has no reader for one of them; names the place to follow back. Most useful with `--changed`. Limits and measurements: [docs/UNREAD_RESULT.md](docs/UNREAD_RESULT.md) |
| Import cycles | `deadcode cycles [--advisory] --json` — per cycle: ties with imported names (cost = distinct names), `cheapest cut`, shortest `circle`; an `allowed_cycles` entry covers any cycle whose members are a subset of it; advisory `kind: package` cycles between sibling packages (never exit 1) |
| Architecture | `deadcode scan` also reports `architecture/shallow-module` (a module/package whose outside-visible functions are > 7 in a wide list and not outnumbered by hidden ones) and `architecture/wide-directory` (> 15 direct members); advisory warnings. Oracle: `examples/architecture-fixture/EXPECTED.md` |
| Size and churn | `deadcode growth --base BASE [--head HEAD] [--json] [files...]` — changed non-test Python files, exact commits; no bloat threshold; `--hotspots` ranks non-test Python and JS/JSX files by commits x lines x max complexity (ruff C901 for Python, pinned Oxlint `complexity` for JS; a language's complexity is omitted with a note when its tool is unavailable) and names each file's most complex function, read-only |
| Function overlap | `deadcode overlaps [paths...] --json` — advisory, pass 1 by default, `--embed` adds pass 2; Python and JS/TS; pairs whose bodies touch SQL/HTTP/argparse/`await`, and all JS/TS pairs, are demoted (hidden; `--all` lists them) |
| Diff gates vs main | `deadcode vulture-changed`, `redundancy`, `runtime-consumer-check` — all with `--compare-branch main` |
| Mutation gate | `deadcode mutation-targets`, `deadcode run-mutmut-changed` — `--compare-branch main` |
| Pseudo-tested functions | `deadcode stub-sensitivity [paths...] [--json]` — advisory: stubs each function body in a scratch copy and lists functions no covering test notices *crashing or failing*; it does **not** find weak assertions (control: with assertions neutralised 11/13 stubs were still detected). Generators are skipped; functions run only at import time are `not covered`; empty and git-ignored dirs are not copied. A stub that exceeds max(2 GiB, 4x baseline RSS) is killed and counted `detected_by: memory`; detection depends on test timeouts; red baseline exits 2. Tests run with the tool's interpreter; for a target venv run `<target-venv>/bin/python -c "import sys; from deadcode_audit.cli import main; sys.exit(main(sys.argv[1:]))" stub-sensitivity ...` with `PYTHONPATH=<tool>/src:<tool-venv>/site-packages` (tool paths last) and `PYTEST_ADDOPTS="-o addopts="`; with pytest >= 9.2 in the target, put a 9.1.x pytest first on `PYTHONPATH` (a stub-induced collection error is exit 4) |
| Helpers | `deadcode rules`, `trend`, `changed-python-files`, `mypy-targets` — `--null` for machine output |

Advisory exit 0 means the audit ran, not that the code is clean; parse errors and command failures are not a clean result.
`growth` reports physical lines (including blanks/comments), functions (including methods/nested/async), classes, import instructions and short function bodies (≤5 lines after an initial docstring). Net change and churn are separate. Syntax errors make AST counts `null`/unknown with file locators, never zero; excluded files and binary churn are explicit. It does not execute source, load a model or alter history. It measures size, not necessity.

Other diff checks compare committed HEAD against the merge base; whole-tree scans include untracked supported source (Python-specific checks still select Python only). Mutation selection skips only strict AST-equivalent changes (such as comments), reports that no-op explicitly, and still selects added or behaviorally changed files.

## JavaScript / TypeScript

Optional; Python-only behaviour is unchanged. `scan`/`ci` accept `.js .cjs .mjs .jsx .ts .cts .mts .tsx` next to Python and run a pinned local **Oxlint 1.90.0** (only that version; Node `^20.19.0` or `>=22.12.0`). Install it once in the **target** checkout:

```sh
npm install --prefix .git/deadcode-js --ignore-scripts --no-audit --no-fund --save-exact oxlint@1.90.0
export DEADCODE_OXLINT="$PWD/.git/deadcode-js/node_modules/.bin/oxlint"
/path/to/deadcode-audit/.venv/bin/deadcode scan src scripts --json --no-history
```

- Scans never install tools, run `npx`, fetch rules, execute sources, load target plugins/configs or auto-fix. A missing/other backend version, malformed reply, incomplete coverage or process failure refuses.
- Roots come from `project.source_roots` (e.g. `[src, javascript]`). Reported: unused local bindings/empty blocks (warnings), unreachable statements and syntax errors (errors). Host-invoked CommonJS exports are not declared dead. Markdown fences, unused-export graphs, reachability, Vulture and mutation stay Python-only.
- **Duplicate code (optional):** with a pinned **jscpd 5.4.3** (MIT; npm integrity `sha512-2Ult/j407sgAx4Z8kW4nOB3wfGwvtyKyPN9XE+tbvNEP/QemBN8pijKtG6zC+8nfMuIiiWjNcez7VZo5ZjJRtA==`; invoked, not vendored) `scan`/`ci` also report `javascript/duplicate-code` (warning, category Duplication): one finding per cluster of exact token clones (≥50 tokens and ≥5 lines, `.js`/`.jsx` compared with each other) that share a file range, located at the first occurrence and listing the other locations. Tests (`*.test.js(x)`, `*.testkit.js(x)`, `testSetup.js`, `__tests__/`, `test_roots`) are excluded. It complements `overlaps`, which finds same-behaviour functions with different control flow. Install and enable in the **target** checkout:

  ```sh
  npm install --prefix .git/deadcode-js --ignore-scripts --no-audit --no-fund --save-exact jscpd@5.4.3
  export DEADCODE_JSCPD="$PWD/.git/deadcode-js/node_modules/.bin/jscpd"
  ```

  Unlike Oxlint it is skipped, with one `note:` on stderr, when `DEADCODE_JSCPD` is unset, names no executable, or reports another version; a started run that fails still refuses. The target's `.jscpd.json` is never read (scratch cwd, absolute paths). Tests: `DEADCODE_JSCPD=... DEADCODE_TEST_OXLINT=... uv run --no-sync pytest -q tests/test_javascript_duplicates.py`.
- JS-containing JSON adds `coverage: {python: N, javascript_typescript: N}`. Scoring uses the existing aggregate formula; it is not a calibrated JS defect rate.
- Batches of ≤128 files, two threads, `DEADCODE_JS_SAFETY_SECONDS` wall-clock cap (default 60, max 120 per batch), replies >8 MiB rejected. `DEADCODE_OXLINT` is one executable, not shell arguments. Real-backend tests: `DEADCODE_TEST_OXLINT="$DEADCODE_OXLINT" uv run --no-sync pytest -q`.
- **Overlaps:** with `--extra javascript` (plus `embeddings` for pass 2), `deadcode overlaps src javascript --json --top 0` extracts functions with official local Tree-sitter grammars (`tree-sitter==0.25.2`; 0.26.0 corrupts memory and is rejected). Both passes compare within a language pool (JS and TS share one; Python↔JS is never compared); strict same-file ancestor/descendant spans (Python too: a method and its nested closure) are skipped. JS-containing JSON adds per-function language, source hash/bytes/byte span, eligibility and embedding status. A file that does not parse is skipped with one `warning:` naming it; the run continues. Bare `&` in JSX text (valid JSX the grammars reject) is parsed, see [docs/JAVASCRIPT.md](docs/JAVASCRIPT.md#parser-compatibility).

Backend contract, primary sources, parser evidence: [docs/JAVASCRIPT.md](docs/JAVASCRIPT.md).

## Extras

```sh
uv sync --all-extras   # or pick: --extra vulture --extra mutation --extra embeddings --extra javascript
uv run --no-sync pytest -q
uv build
```

- **Two-pass overlaps** (`overlaps`; pass 2 is opt-in via `--embed`, pass 1 alone is the default): pass 1 is deterministic (structural tokens + API-name Jaccard, `--threshold`, keys `pairs`/`count`); pass 2 embeds each function with `codesage/codesage-small-v2` (pinned revision, embed-only, masked mean-pool, L2, cosine) and lists each function's top-3 neighbours missing from pass 1 as type-4 candidates (keys `embed_pairs`/`embed_count`). Without `--embed` (or with the legacy `--no-embed`) only pass 1 runs; if loading or running the model fails for any reason (missing torch/transformers, no model, an exception inside transformers) the command prints one `warning:` line naming the cause to stderr and returns pass 1 (`embed_active: false`). The pinned CodeSage remote code currently needs transformers <5: on 5.x (`'CodeSageModel' object has no attribute 'all_tied_weights_keys'`) pass 2 falls back to pass 1 with that warning. The first run downloads CodeSage (~1 GB) and executes its pinned repository code (`trust_remote_code`, pinned ids only); inference is local CPU, no paid API; `--top N` applies per pass (`0` = all). On 50 real helpers with hand-written type-4 rewrites CodeSage embed-only reached recall@3 0.92 vs 0.63 for pass 1; candidates are leads, not proof of equivalence or permission to delete code. Memory grows quadratically with eligible function count — supervise large runs. `overlaps` never pairs a function with a caller that only wraps it (the caller's own tokens, after deleting the invoking statement, are below `--min-tokens`), and skips test files; a caller with its own logic is still compared. Pass 2 then re-embeds each function with all identifiers renamed (v0, v1, … by first appearance; literals kept) and keeps a candidate only if its identifier-blind cosine is at least the median over the candidate list, which removes pairs that look alike only because one function calls the other or they share names; `embed_pairs_total` and `embed_pairs` count the pairs kept, and JSON `identifier_blind` says whether the cut ran.
- **Mutation** (`mutmut` 3.7.0): POSIX only — use macOS/Linux/WSL. The native owner copies broad roots but mutates only the selected files. Failed baselines stop the run; repeated test passes, subprocess associations and process identity remain isolated. Repository-read assets belong in `project.mutation_also_copy`. Runs use a disposable `mutants/` directory, plus a private cleaned scratch tree for every pytest pass/fork. The mutation-only per-test safety default is 5s; `DEADCODE_MUTMUT_TEST_TIMEOUT_SECONDS` can override it within `(0, 60]`. Explicit `[tool.mutmut].pytest_add_cli_args` timeout settings are preserved unless the environment overrides them; broad global suite addopts are not the mutation budget.
- Install extras together: a subsequent exact sync with fewer extras removes previously installed ones. The Vulture integration test requires its extra.

Upstream notices: [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
License: [MIT](LICENSE). Changes: [CHANGELOG.md](CHANGELOG.md).
