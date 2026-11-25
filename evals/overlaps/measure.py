"""Measure `deadcode overlaps` policies on a labelled pair corpus (no source bodies are printed or written).

    python3 evals/overlaps/measure.py [--corpus evals/overlaps/corpus/pairs.jsonl] [--ledger .../overlap-ledger.tsv]

A *policy* decides, per pair, whether the detector would SHOW it. Precision = TP/shown, recall = TP shown / all TP in
the corpus (recall is relative to this labelled corpus only, not to every duplicate in the repo).
Corpus rows are stratified, so raw precision is NOT the precision of the default output; `weighted` post-stratifies
pass-1 rows by (language, score band) using the full ledger as the population (labelled rows stand for their band).
"""

from __future__ import annotations

import argparse
import ast
import csv
import json
import math
import sys
import textwrap
from collections import Counter, defaultdict
from collections.abc import Callable
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE.parents[1] / "src"))
from deadcode_audit.overlap import (
    shape,
)

THRESHOLDS = (0.55, 0.6, 0.7, 0.8, 0.85, 0.9, 0.95)
TOP_EXCLUDED = 100  # the corpus excludes the 100 top-ranked rows of each pass (reviewed separately)
BANDS = ((0.55, 0.7), (0.7, 0.8), (0.8, 0.9), (0.9, 1.01))


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if not n:
        return 0.0, 0.0
    p, d = k / n, 1 + z * z / n
    c, a = p + z * z / (2 * n), z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return (c - a) / d, (c + a) / d


def load(corpus: Path) -> list[dict]:
    rows = [json.loads(line) for line in corpus.read_text().splitlines() if line.strip()]
    return [r for r in rows if r["final"] in ("TP", "FP")]


def p1(r: dict) -> float | None:
    v = r["scores"]["pass1_combined"]
    return float(v) if v != "" else None


def emb(r: dict) -> float | None:
    v = r["scores"]["pass2_embed"]
    return float(v) if v != "" else None


Policy = Callable[[dict], bool]


def report(name: str, rows: list[dict], policy: Policy, total_tp: int) -> str:
    shown = [r for r in rows if policy(r)]
    tp = sum(r["final"] == "TP" for r in shown)
    lo, hi = wilson(tp, len(shown))
    prec = f"{tp / len(shown):.2f} [{lo:.2f},{hi:.2f}]" if shown else "  n/a"
    return f"{name:46} shown {len(shown):3}  TP {tp:2}  precision {prec:18} recall {tp}/{total_tp} = {tp / max(1, total_tp):.2f}"


def sweep(rows: list[dict], total_tp: int) -> None:
    print("== pass 1, combined >= t (rows = labelled pairs shown) ==")
    for lang in ("all", "py", "js"):
        for t in THRESHOLDS:
            sel = lambda r, t=t, lang=lang: (p1(r) or -1) >= t and (lang == "all" or r["lang"] == lang)
            print(report(f"{lang:3} t>={t}", rows, sel, total_tp))
        print()
    print("== pass 2 only (embedding candidates pass 1 did not report), embed >= t ==")
    for lang in ("all", "py", "js"):
        for t in (0.0, 0.7, 0.8, 0.9):
            sel = lambda r, t=t, lang=lang: p1(r) is None and (emb(r) or -1) >= t and (lang == "all" or r["lang"] == lang)
            print(report(f"{lang:3} embed>={t}", rows, sel, total_tp))
    print()


def ledger_counts(ledger: Path | None) -> dict[tuple[str, int], int]:
    """Population rows per (language, band index) for pass 1."""
    out: Counter[tuple[str, int]] = Counter()
    if ledger is None or not ledger.exists():
        return out
    with ledger.open() as fh:
        for row in csv.DictReader(fh, delimiter="\t"):
            if row["pass"] != "pass1" or int(row["rank"]) <= TOP_EXCLUDED:  # corpus excluded the top-100 ranks
                continue
            lang = "py" if row["left_path_line_col"].split(":")[0].endswith(".py") else "js"
            c = float(row["combined"])
            for i, (lo, hi) in enumerate(BANDS):
                if lo <= c < hi:
                    out[(lang, i)] += 1
    return out


def pass2_population(ledger: Path | None) -> int:
    if ledger is None or not ledger.exists():
        return 0
    with ledger.open() as fh:
        return sum(1 for row in csv.DictReader(fh, delimiter="\t") if row["pass"] == "pass2" and int(row["rank"]) > TOP_EXCLUDED)


def weighted(rows: list[dict], policy: Policy, pop: dict[tuple[str, int], int]) -> str:
    """Estimated default-output (pass 1, >=0.55) precision and rows: each (lang, band) stratum's labelled kept-rate and
    precision are scaled by its ledger population. Strata with no labelled rows contribute nothing (flagged)."""
    est_rows = est_tp = 0.0
    gaps = []
    for (lang, i), n in sorted(pop.items()):
        lo, hi = BANDS[i]
        stratum = [r for r in rows if r["lang"] == lang and p1(r) is not None and lo <= p1(r) < hi]
        if not stratum:
            gaps.append(f"{lang}{BANDS[i]}")
            continue
        kept = [r for r in stratum if policy(r)]
        est_rows += n * len(kept) / len(stratum)
        est_tp += n * sum(r["final"] == "TP" for r in kept) / len(stratum)
    prec = f"{est_tp / est_rows:.3f}" if est_rows else "n/a"
    return f"est. rows {est_rows:8.0f}  est. real {est_tp:7.0f}  est. precision {prec}" + (f"  (unlabelled strata: {gaps})" if gaps else "")


def effects(source: str) -> frozenset[str]:
    tree = ast.parse("if 1:\n" + textwrap.indent(source, "    "))
    return shape.python_effects(tree.body[0].body[0])


def attach_effects(rows: list[dict]) -> None:
    for r in rows:
        r["effects"] = effects(r["left_src"]["text"]) | effects(r["right_src"]["text"]) if r["lang"] == "py" else frozenset()


def loops(rows: list[dict], pop: dict[tuple[str, int], int], pass2_pop: int, total_tp: int) -> None:
    """Cumulative detector loops, each judged by the corpus (labelled pairs) and by the ledger-weighted estimate."""
    attach_effects(rows)
    pass2_only = lambda r: p1(r) is None
    l0 = lambda r: pass2_only(r) or p1(r) >= 0.55
    l1 = lambda r: l0(r) and not r["effects"]
    l2 = lambda r: l1(r) and r["lang"] == "py"
    l3 = lambda r: l2(r) and not pass2_only(r)
    band = lambda r: r["lang"] == "py" and (p1(r) or 0) >= 0.8
    print("== loops, cumulative (corpus rows shown / precision / recall; weighted = ledger-population estimate, pass 1) ==")
    for name, pol in (("L0 today's default (t=0.55, both passes)", l0), ("L1 + demote effectful bodies", l1),
                      ("L2 + JS/TS informational", l2), ("L3 + pass 2 opt-in", l3)):
        print(report(name, rows, pol, total_tp))
        print(f"{'':6}py>=0.8 band: " + report("", [r for r in rows if band(r)], pol, sum(r["final"] == "TP" for r in rows if band(r))).strip())
        hold = [r for r in rows if r["set"].startswith("blind")]
        print(f"{'':6}hold-out only: " + report("", hold, pol, sum(r["final"] == "TP" for r in hold)).strip())
        p2 = pass2_pop if pol is l0 else 0
        print(f"{'':6}weighted pass 1: " + weighted(rows, lambda r, pol=pol: pol(r), pop) + (f"  (+{p2} pass-2 rows)" if p2 else ""))
    print("\nablation on the py>=0.8 band (atom alone):")
    for atom in ("sql", "http", "argparse", "await"):
        hit = [r for r in rows if band(r) and atom in r["effects"]]
        print(f"  {atom:11} demotes {len(hit):2}, of which TP {sum(r['final'] == 'TP' for r in hit)}")
    print()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--corpus", type=Path, default=HERE / "corpus" / "pairs.jsonl")
    ap.add_argument("--ledger", type=Path, default=HERE / "corpus" / "overlap-ledger.tsv")
    args = ap.parse_args()
    rows = load(args.corpus)
    total_tp = sum(r["final"] == "TP" for r in rows)
    print(f"corpus: {len(rows)} labelled pairs, {total_tp} TP\n")
    sweep(rows, total_tp)
    pop = ledger_counts(args.ledger)
    loops(rows, pop, pass2_population(args.ledger), total_tp)
    print("== population-weighted, pass 1 >= 0.55, by language ==")
    for lang in ("py", "js"):
        sub = {k: v for k, v in pop.items() if k[0] == lang}
        print(f"{lang}: population rows {sum(sub.values())}; " + weighted(rows, lambda r: True, sub))
    print("all: " + weighted(rows, lambda r: True, pop))
    # per-band table
    print("\n== precision per (lang, band) ==")
    for lang in ("py", "js"):
        for i, (lo, hi) in enumerate(BANDS):
            s = [r for r in rows if r["lang"] == lang and p1(r) is not None and lo <= p1(r) < hi]
            tp = sum(r["final"] == "TP" for r in s)
            print(f"{lang} [{lo},{min(hi, 1.0)}]  n={len(s):3} TP={tp:2} pop={pop.get((lang, i), '?')}")
    by_set: dict[str, Counter] = defaultdict(Counter)
    for r in rows:
        by_set[r["set"]][r["final"]] += 1
    print("\nsets:", {k: dict(v) for k, v in by_set.items()})


if __name__ == "__main__":
    main()
