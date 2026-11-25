# Calibrating `deadcode overlaps`: which pairs are real?

Commit fe85dc7, deadcode-audit 61018eb, audit of 2026-11-25. Reproduce: `python3 analyze.py` (this dir).
Rubric (one for everyone): **TP** = same logic, same contract; one shared helper (parameterising only
the differences) would remove real duplication, keep behaviour, and be simpler than the two copies.
Trivial one-liners and framework boilerplate are not TP. **FP** = similar shape only.

## Data
| set | pairs | how labelled | agreement |
|---|---|---|---|
| stratified sample (pass × language × score band × pattern, incl. "needs-context", excl. top-100) | 108 | 2 independent reviewers | 107/108, kappa 0.94 (P097 excluded as ambiguous) |
| blind hold-out = all remaining Python pass-1 pairs with combined ≥ 0.8 (not in sample, not top-100) | 54 | 2 independent reviewers | 53/54, kappa 0.96 (H004 adjudicated TP by the lead from the code) |
Lead re-read ≈20 pairs in code: labels held. Caveat: reviewers are the same model family, so
correlated mistakes are possible; the lead check is the only independent one.

## Findings
1. **Only ~8% of the sample is real** (9 of 107). The detector's 9,367 rows are mostly noise.
2. **Pass 2 (embeddings, ~11 min, 2 GB) added nothing in this sample**: 0/50 pairs found only by pass 2
   were real (0/12 with embedding ≥ 0.8); every real pair was already found by pass 1 at combined ≥ 0.81.
   Caveat: n = 50, upper 95% bound ≈ 7%.
3. **Python pass-1 pairs with combined ≥ 0.8 are the worthwhile worklist** (75 pairs in the whole tree).
   Real: 28 of the 69 labelled by us (41%, CI 30–52%). JS: 1 real of 24 sampled (pass 1) — JS output is noise.
4. **The score does not separate real from false inside that band**: combined ≥ 0.9 → 9/16 (56%), 0.8–0.9 → 19/53 (36%).
   Same-file pairs 10/37 (27%) vs cross-file 18/32 (56%).
5. **What does separate them is what the code touches**, not how similar it looks.
   "pure" = neither body uses SQL (`.execute`, sqlite3), HTTP, argparse, `await` or `self.` state:

| subset (Python, pass-1 combined ≥ 0.8) | real / n | precision | 95% CI |
|---|---|---|---|
| hold-out, all | 20/54 | 37% | 25–50% |
| hold-out, **pure** | 18/32 | **56%** | 39–72% |
| hold-out, not pure | 2/22 | 9% | 3–28% |
| pooled (sample+hold-out), pure | 24/38 | 63% | 47–77% |
| pooled, not pure | 4/31 | 13% | 5–29% |
   Rule "Python ∧ pass 1 ≥ 0.8 ∧ pure": +19 pp precision over the band alone on the hold-out, recall of real
   pairs 18/20 = 90%. Over today's default (all languages, threshold 0.55; ≈16% on the sample) it is ×3–4.
6. Typical real duplicates: strict env-bool/int parsing, UTC-datetime normalisation, JSON file read/write
   (atomic and plain), SHA-256 helpers, socket-guard wrappers, lock/409 translation, singleton-with-lock factories.
   Typical false positives: thin route/API wrappers, SQL scaffolding around different queries, constructors,
   provider adapters, argparse registration, React render/callback shapes.

## Limits (read before acting)
- The "pure" definition was written after seeing sample false positives; hold-out is independent of the
  sample pairs but not of the idea, and splits by pair, not by file. CIs overlap (39–72% vs 25–50%):
  the gain is likely, not proven.
- 28 real pairs total: too few to tune more than one rule; do not add thresholds on top.
- Labels judge "worth extracting", not "identical bytes". Trivial identical helpers (plural formatters) are FP by rubric.

## Recommendations (proposals; nothing was changed)
1. Routine run: `deadcode overlaps --no-embed`, read only Python pairs with combined ≥ 0.8; skip JS output
   and the embedding pass (use it only if a new SOTA embedder is evaluated on this gold set first).
2. Upstream proposal for deadcode-audit: demote pairs where a body touches SQL/HTTP/argparse/`self.` state or is a
   ≤3-call thin wrapper; report the "pure" set first. Needs its own non-overfitting review (aislop-detector-loop rules)
   before any detector change; this gold set (108 + 54) is the regression corpus.
3. Worklist: the ≈28 labelled real Python pairs (gold.tsv `gold=TP` + holdout labels) are candidate dedups; each
   needs the usual subtract-before-adding judgement (some helpers would be more complex than the copies).
