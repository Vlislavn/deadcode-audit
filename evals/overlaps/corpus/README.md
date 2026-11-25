# Handoff to the deadcode-audit agent: labelled overlaps dataset + calibration proposal

From the zotero-summarizer session of 2026-11-25 (owner request: "give the deadcode agent the labelled dataset, let him
put it in his repo and work"). Detector under test: this repo at `61018eb` (`deadcode overlaps`, 2 passes).
Source repo snapshot: zotero-summarizer commit `fe85dc7f33d499ac748f841f3e625909f07021b0`.

**This folder is untracked and temporary (`incoming/`).** Move what you keep into your own layout, then delete the folder.

## Files
| file | what |
|---|---|
| `pairs.jsonl` | 162 labelled function pairs, self-contained (both bodies embedded). Fields: `id, set, pass_found, lang, ledger_pattern, scores{pass1_combined,pass1_struct,pass1_api,pass2_embed}, left/right (path:line), label_a, label_b, reason_a, reason_b, final, final_source, left_src/right_src{start,end,text,extraction}`. `extraction` = `ast` (Python, exact) or `brace-heuristic` (JS/TS, approximate). |
| `calibration.md` | method, results, limits, recommendations (read first) |
| `analyze.py` | reproduces every number in `calibration.md` from `pairs.jsonl` alone (`python3 analyze.py`) |
| `overlap-ledger.tsv` | all 9,367 rows the detector emitted on that tree (pass, rank, endpoints, struct/api/embed/combined). Its `classification` column is **pattern-based by a helper, NOT ground truth** — use only the score columns and endpoints |
| `audit-report.md` | the whole-tree audit that produced the ledger (counts, resources: pass 2 = 660 s, 2.0 GiB RSS) |

## Labels
`final` ∈ {TP, FP, UNSURE-excluded}. Rubric: **TP** = same logic under the same contract, so one shared helper
(parameterising only the differences) would remove real duplication, keep behaviour, and be simpler than the copies;
trivial one-liners and framework boilerplate are not TP. **FP** = similar shape only.
Two independent reviewers (same model family) per pair; agreement 107/108 (kappa 0.94) and 53/54 (kappa 0.96);
disagreements were excluded (P097) or adjudicated by reading code (H004 → TP). ~20 pairs were re-read by the lead.
Sets: `stratified_sample` (108 pairs: pass × language × score band × ledger pattern, "needs-context" included, top-100 excluded) and
`blind_holdout_py_pass1_ge_0.8` (54 pairs = all remaining Python pass-1 pairs with combined ≥ 0.8; labelled blind).

## Findings you should know (details in `calibration.md`)
1. Only 8% of the stratified sample is real (9/107). Pass-1 JS: 1 real of 24.
2. Pass 2 (embeddings) found 0 real pairs that pass 1 had not (0/50 pass-2-only pairs; 0/12 with embed ≥ 0.8).
3. Python pass-1 pairs with combined ≥ 0.8: 28/69 real (41%). The score does not separate them further (≥0.9 → 56%, 0.8–0.9 → 36%).
4. What separates them is what the code touches. "pure" = neither body uses SQL (`.execute`, sqlite3), HTTP, argparse, `await`, or
   `self.` state: hold-out precision 56% [39–72] vs 37% [25–50] for the band alone; recall of real pairs 18/20. Not-pure: 2/22 real.
   The rule was invented after seeing the sample's false positives; the hold-out is independent of the sample *pairs*, not of the idea,
   and is split by pair not by file. Gain likely, not proven.
5. Typical real: strict env-bool/int parsing, UTC-datetime normalisation, JSON read/write (plain and atomic), SHA-256 helpers,
   socket-guard wrappers, lock→409 translation, locked singleton factories. Typical FP: thin route/API wrappers, SQL scaffolding around
   different queries, constructors, provider adapters, argparse registration, React render/callback shapes.

## Proposed work (yours to accept, reorder or reject)
1. Store the dataset in your repo as a regression/calibration corpus (e.g. under `tests/fixtures/` or `evals/`), keep `analyze.py` next to it.
2. Evaluate the current detector on it: precision/recall of `combined ≥ t` for t in 0.55…0.95, per pass and per language.
3. Following your own one-detector-per-loop + non-overfitting discipline (shape rules, not values from this corpus; a generalisation test on a
   DIFFERENT repo — this corpus comes from one repo only): candidate loops, one at a time:
   a. demote/skip pairs where a body touches SQL/HTTP/argparse/`self.` state, or is a ≤3-call thin wrapper (the "pure" idea, expressed as a shape rule);
   b. JS/TS pass-1 output is ~noise here: report it as informational or behind a flag;
   c. make pass 2 opt-in/off by default unless an embedder beats pass 1 on this corpus (REQ: replace only when better on real data).
4. Report a score for each loop with the corpus before/after (precision, recall, count of rows shown) — not a prettier number: the goal is that
   a reader sees mostly real duplicates.

## Cautions
- The bodies in `pairs.jsonl` are source code of the private zotero-summarizer project. Before committing this corpus to a PUBLIC repo,
  get the owner's decision (strip bodies and keep only metrics/shape features, or anonymise). Do not commit as-is without asking.
- Same-model labelling: expect some correlated errors; add a human spot check before treating the corpus as ground truth.
- 29 real pairs total: enough to find one rule, not enough to tune several thresholds.
