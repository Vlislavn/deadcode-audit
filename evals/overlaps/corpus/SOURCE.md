# Source of this corpus

Pairs, ledger and audit come from https://github.com/Vlislavn/zotero-summarizer (public) at commit
`fe85dc7f33d499ac748f841f3e625909f07021b0`; every `path:line` is relative to that commit. Detector under test:
deadcode-audit `61018eb`. Original handoff notes: `README.md`, `calibration.md`.
Labels come from one model family (two independent reviewers + lead re-read of ~20 pairs). No human check was done
(owner declined, 2026-11-25): treat as model-labelled, not ground truth.
`overlap-ledger.tsv`'s `classification`/`why` columns are pattern-based helper output, not labels.
