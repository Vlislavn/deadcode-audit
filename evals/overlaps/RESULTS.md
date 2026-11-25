# `deadcode overlaps` loops on the zotero-summarizer corpus (161 labelled pairs, 29 TP)

Reproduce: `python3 evals/overlaps/measure.py`. Labels are model-made (single family); no human check was done.
Recall is relative to the 29 labelled TPs. The corpus excludes the top-100 ranks of each pass, i.e. exactly what the default `--top 50` shows.

| loop (cumulative) | rows shown | TP | precision | recall | py>=0.8 band precision | hold-out precision |
|---|---|---|---|---|---|---|
| L0 default (t 0.55, both passes) | 161 | 29 | 0.18 | 29/29 | 28/69 = 0.41 | 20/54 = 0.37 |
| L1 demote SQL/HTTP/argparse/await bodies | 116 | 27 | 0.23 | 27/29 | 26/44 = 0.59 | 19/36 = 0.53 |
| L2 JS/TS pass 1 informational | 67 | 26 | 0.39 | 26/29 | 26/44 | 19/36 |
| L3 pass 2 opt-in (`--embed`) | 55 | 26 | 0.47 | 26/29 | 26/44 | 19/36 |

Rejected: `self-state` atom (first draft). Corpus: 2 of its 4 demotions were real. A second repo (Hephaestus_fork, py>=0.8, 56 pairs):
it demoted 44, including four byte-identical `action_quit` methods. Removed. Thin-wrapper atom: 1 pair demoted, 0 TP, so no evidence; not shipped.
Not done: the threshold (py 0.55-0.8 is 0/18 labelled) is a value taken from this corpus, so it is left for the owner.
