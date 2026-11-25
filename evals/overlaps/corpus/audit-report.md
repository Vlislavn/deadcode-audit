# Zotero Summarizer — whole-tree deadcode audit

2026-11-25 · main checkout at `fe85dc7f33d499ac748f841f3e625909f07021b0` · project `.venv`

**Result:** guarded refresh and both scans passed. The audit found **three in-tree dead-code candidates**, **no unallowlisted hard import cycle**, and **no redundant transforms**. CodeSage completed in **660.73 s** with **2,163,900,416 B (2.02 GiB)** peak RSS. No app code, config, detectors, or data were edited by this audit. The only audit-owned repository diff is `uv.lock:1058`.

## Checks

| Check / command | Expected | Observed | Status |
|---|---|---|---|
| Preflight: `df -h /`; `memory_pressure -Q`; `sysctl vm.swapusage`; `pgrep -fl '[/]bin/deadcode\|[m]ake scan-overlaps'`; `ps` | ≥30 GiB available, memory headroom, no duplicate audit or Python zombie | 72 GiB free, 80% memory free; no audit match (pgrep exit 1); protected PID 97788 alive. See [initial sweep](sweep-before.log). | Passed |
| `uv lock --upgrade-package deadcode-audit` | Lock only detector or detector deps | Exit 0; 329 packages resolved; detector commit advanced. [Raw](uv-lock.log) | Passed |
| `git diff --stat -- uv.lock`; `git diff -- uv.lock` | No unrelated package changes | Exit 0; 1 insertion / 1 deletion on detector Git source line. [Stat](uv-lock-stat.log) · [diff](uv-lock.diff) | Passed |
| `uv sync --inexact --extra dev --dry-run` | No core app package changes | Exit 0; only one detector uninstall and one install proposed. [Raw](uv-sync-dry-run.log) | Passed |
| `uv sync --inexact --extra dev` | Sync only the reviewed change | Exit 0; replaced only `deadcode-audit==0.2.0`, as confirmed by [sync](uv-sync.log) and [installed metadata](installed-after.log). | Passed |
| `make deadcode-refresh` | Do not invoke the unguarded target | Not invoked directly; ran its guarded component commands above. | Not run |
| `make scan` | Advisory run, exit 0 | Exit 0; all eight section headers present. See counts below and [full output](scan.log). The recipe masks subcommand exits; this is not a lint/test pass. | Passed |
| `/usr/bin/time -l -o … make scan-overlaps` | Run alone in foreground, ≤1,800 s, <4 GB RSS and embeddings active | Exit 0; 660.73 s, 2,163,900,416 B time RSS, 2,096,152,576 B sampled tree peak; no tripwire; [stdout/JSON](scan-overlaps.log) · [stderr](scan-overlaps.stderr.log) · [time](scan-overlaps.time.log) · [guard](overlap-guard.log). | Passed |
| Postflight: `pgrep -fl '[/]bin/deadcode\|[m]ake scan-overlaps'`; `ps`; `df -h /`; `memory_pressure -Q` | No audit process leaks or Python zombies; PID 97788 untouched | No matches (pgrep exit 1), no zombie Python; 68 GiB disk and 78% memory free immediately after; protected app alive. [Overlap preflight](overlaps-sweep-before.log) · [postflight](sweep-after.log). | Passed |
| `.venv/bin/deadcode reachability-scan --top 0` | Recover all 143 rows (103 hidden by default) | Exit 0; all rows emitted, counted and classified. [Raw](reachability-all.log) | Passed |
| Quality scan `javascript/duplicate-code` (jscpd) | Run only if the expected executable is configured | Detector explicitly skipped it: `DEADCODE_JSCPD does not name an executable`. Oxlint executable present; embeddings still included JavaScript. | Not run |
| `make test`, `make lint`, `make check` | Do not run against the live app checkout | Not invoked, per assignment. | Not run |
| `git status --short`; `git diff --cached --name-only` | Only approved changes; no staging | Exit 0; only `uv.lock` from audit, lead's `.pre-commit-config.yaml` and `tools/precommit/README.md`, owner's `.gitignore` and `treetest/`; index empty. [Raw](git-status-final.log) | Passed |

### Refresh and resource guard

- `uv.lock:1058` and the installed Git commit: `b05930ea3604e4f23b761c887324f666918d5dfe` → `61018eb665676e427aa188bf3a8f499d4fc81608`. Package version stayed `0.2.0`. No core package changes; lock is unstaged and uncommitted. Original: [uv.lock.orig](uv.lock.orig).
- Overlap preflight showed 71 GiB disk and 78% memory free. The foreground watchdog sampled audit process-group RSS every 0.5 s, with 4,000,000,000 B and 1,800 s cutoffs plus RAM/swap tripwires. Free memory sampled no lower than 75%; swap use did not grow above baseline. No other heavy process **from this audit** ran in parallel. The live app and other users' processes were not stopped; an unrelated pre-existing ActivityWatch `<defunct>` child was unchanged.
- Pinned, cached `codesage/codesage-small-v2` revision `4844c2f24b25e181aa43ca058cc73dd2622565c1` ran offline on CPU, 512-token limit. 6,860 functions scanned (3,892 Python, 2,968 JavaScript), 5,110 embedded/compared (3,021 Python, 2,089 JavaScript). Temporary package/model/embedding caches were confined to scratch and removed after use.

## Findings by command

| Command | Section | Emitted count | Classification / coverage |
|---|---|---:|---|
| `make scan` | Dead symbols | 143 (40 printed) | [143 classified](dead-symbols.md): **3 TP, 136 FP, 4 needs-context**; 96 unresolved-name and 47 decorated rows. |
| `make scan` | Import cycles | 17 groups | [16 TP, 1 FP](import-cycles.md): 1 hard allowlisted, 9 soft, 7 package projections; some projections repeat module-level loops. TP means actual graph coupling, not automatically a bug. |
| `make scan` | Function overlaps, pass 1 | 50 printed | **9 TP, 41 FP**. These are the first 50 of the uncapped pass 1 below; do not add them twice. |
| `make scan` | Redundant transforms | 0 | Empty section: the detector's explicit-file mode is silent with zero findings. Nothing to classify. |
| `make scan` | Vulture ≥60% | 421 | Raw diagnostics; not independently adjudicated. |
| `make scan` | AI-slop | 5 | Raw diagnostics from `tools/precommit/check_slop.py dump`; not independently adjudicated. |
| `make scan` | Quality (Python + JS/TS) | 151 | 0 errors, 149 warnings, 2 info across 92 paths; Python 142, frontend 9 (directory architecture warnings). Score 16/100; JS jscpd was skipped. |
| `make scan` | McCabe >15 | 11 | Ruff `C901`; largest: `run_question_evidence` 23, `mark_processed_read` 22, `run_benchmark` 21. |
| `make scan-overlaps` | Uncapped pass 1 | 4,118 | 810 Python / 3,308 JavaScript; **39 TP, 608 FP, 3,471 needs-context**. |
| `make scan-overlaps` | Pass 2, embeddings | 5,249 | 3,289 Python / 1,960 JavaScript; **9 TP, 60 FP, 5,180 needs-context**. |

### Classification evidence

- [Dead symbols](dead-symbols.md): every path:line and reason; [definition/consumer lookup evidence](dead-consumers.tsv). Routes, MCP registrations, lazy exports, child-program strings and tests-only APIs are not dead.
- [Import cycles](import-cycles.md): every reported group and emitted import location; storage's hard cycle is an intentional `repositories` / connection-helper seam. The `api` ↔ `services` package projection conflates the allowed `api.errors` leaf with the API package.
- [Top 100 overlap rows](overlap-top100.md): top 50 per pass in detector order, individually reviewed (98 distinct pairs, because two occur in both top lists). [Pattern rationale and counts](overlap-patterns.md) covers the remainder. [Full pair ledger](overlap-ledger.tsv) carries both endpoints, scores, mode, pattern, class, and one-line reason for **all 9,367 rows** (9,203 distinct pairs; 164 appear in both passes). [Source evidence](overlap-source.json) contains all 4,534 participating source spans verified against emitted hashes. The pattern-classified tail is not an individual semantic review; uncertain equivalence is `needs-context`, not evidence to remove code.

## Suggestions, ordered by value (no edits)

1. `zotero_summarizer/models/triage.py:400`, `zotero_summarizer/storage/_repo_results.py:90,126` — Confirm the old dimension-override feature is retired, then remove the unwired request and writers together.
2. `zotero_summarizer/services/search/_question_evidence.py:162` — Separate admission/budget resolution from per-candidate evidence work; preserve session deletion checks and receipts.
3. `zotero_summarizer/services/triage/feeds/_tick_phases.py:265` — Separate ID collection from per-source mark-and-record paths; preserve Zotero retry and commit behavior.
4. `zotero_summarizer/services/golden/feedback_analysis/inputs.py:281`, `zotero_summarizer/services/golden/feedback_analysis/provenance.py:167` — Share duplicate-key JSON handling within feedback analysis while keeping boundary-specific errors.
5. `zotero_summarizer/services/library/_ranking.py:68`, `zotero_summarizer/services/triage/daily_select/_analyzed.py:36` — Share title-only normalization used for display dedup, without changing keys or ranking policy.
6. `zotero_summarizer/cli/_candidates.py:71`, `zotero_summarizer/cli/_similar.py:106` — Share watchdog/flush/exit plumbing if those commands are next changed; keep each CLI's timeout and runner.
7. `zotero_summarizer/services/search/discovery.py:19`, `zotero_summarizer/services/search/pipeline.py:230` — Move the specific coverage/client dependency out of pipeline if editing Search orchestration; the current soft loop is not blocking.

## Limits and risks

- Scope is the configured `zotero_summarizer` and `frontend/src` source tree, with `tests` as reachability context; `data/`, caches and generated output were excluded. Static evidence does not prove absence of downstream consumers, runtime behavior, or code defects. Quality/Vulture counts are diagnostic totals, not confirmed issues.
- JS token-based jscpd coverage was unavailable; overlap embeddings and the other static diagnostics do not replace it.
- High structural/API similarity often means route wrappers, callback boilerplate, or callers matching callees. Do not merge by similarity score or remove test-only surfaces. `needs-context` rows are not removal candidates.
- `uv.lock` and the installed detector intentionally remain updated; PID 97788 was not restarted/signalled. Authorized rollback, if requested: `git checkout uv.lock && uv sync --inexact --extra dev`; not executed.
