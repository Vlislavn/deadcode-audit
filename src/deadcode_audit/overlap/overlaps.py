"""On-demand, advisory function-overlap audit: full all-pairs, two passes.

Pass 1 (deterministic, always runs): every function in ``src/`` (Python, plus JavaScript/TypeScript when the
``javascript`` extra is installed) is compared against every other within its language pool (upper-triangle,
each pair once; strict same-file ancestor/descendant source-span pairs, e.g. a method and its nested closure, and call-site
pairs, a function and a caller that is only glue around it, are skipped);
score = 0.6 * structural token similarity + 0.4 * API-name Jaccard.
Pass 2 (CodeSage embed-only, default): each function's top-``_EMBED_TOPK`` cosine neighbours that pass 1 did
not already report are added as type-4 (same behaviour, different code) candidates, ranked by cosine. A second
embedding of the IDENTIFIER-BLIND text then keeps a candidate only if its blind cosine is at least the median blind
cosine over the candidate list (Type-2 clone preprocessing: a function and its call site stop sharing the callee's name).
Pass 2 also applies a measured cosine floor (``_EMBED_COSINE_FLOOR``) and a lower token floor
(``_EMBED_MIN_TOKENS``); the identifier-blind median cut is off by default. The embedder is dependency-INJECTED (``overlap_embed.get_embedder``), so this module imports without
torch/numpy and tests pass a fake embedder. If the model or its extras are missing, or loading/running it fails for any reason, ``run`` warns once
and returns pass 1 only. On-demand only — never a gate, ``run`` always returns 0.

Reuses the Tier 6 primitives in :mod:`deadcode_audit.overlap.clones` (tokens, structural similarity, the
API-surface Jaccard) and :mod:`deadcode_audit.diffscope` (the ``src`` corpus). The sound length
pre-filter is inlined so a passing pair is never dropped.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import statistics
import sys
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from deadcode_audit import config, javascript, layout, scan
from deadcode_audit.framework import safe_parse
from deadcode_audit.overlap import blind, clones, shape

if TYPE_CHECKING:
    import numpy as np

EmbedFn = Callable[[list[str]], "np.ndarray"]

# Fixed scoring weights (tool-owned constants, not user flags).
_W_STRUCT, _W_API = 0.6, 0.4

# API-surface Jaccard gate; lower than clones' 0.6 for recall. (CLI flag defaults — threshold 0.55,
# top 50, min-tokens 40, model — are the single source in cli.py's argparse; run() takes them explicitly.)
_SEMANTIC_THRESHOLD = 0.3

# Pass 2 keeps each function's top-3 cosine neighbours (the q162 v2 rule was evaluated at recall@3).
_EMBED_TOPK = 3

# Pass 2 needs no 40-token floor: measured 27.11.2026 on 40 planted type-4 clones, 12 of them never entered
# pass 2 only because their counterpart had fewer than 40 normalised tokens, and embeddings scored those pairs
# fine. 12 tokens is the measured sweet spot: 5 recovered nothing more on the planted set and added boilerplate
# ``detect <-> detect`` pairs (cosine 1.000) on this repository.
_EMBED_MIN_TOKENS = 12

# Cosine floor. Measured on the same corpus (155 846 comparable pairs, 39 planted clones with both sides in the
# corpus): every planted pair scored >= 0.90 except one outlier at 0.603, while only 53 of 155 846 background
# pairs reached 0.80. Without a floor pass 2 emitted 468 pairs for 28 real (6% precision); with 0.80 it emits
# about 53 for 38 (72%). The floor is a pointer threshold, not a verdict.
_EMBED_COSINE_FLOOR = 0.80


@dataclass(frozen=True)
class _SourcedFunc:
    """A clone fingerprint record plus the function's source text (for embedding)."""

    record: clones.FuncRecord
    source: str
    blind_source: str = ""  # identifier-blind source (blind.py) for the second embedding signal; "" -> use ``source``
    effects: frozenset[str] = frozenset()  # shape.python_effects atoms; empty for JS/TS


@dataclass(frozen=True)
class OverlapPair:
    """One ranked overlapping pair with its per-signal sub-scores (``embed`` None == deterministic)."""

    a_file: str
    a_line: int
    a_symbol: str
    b_file: str
    b_line: int
    b_symbol: str
    combined: float
    struct: float
    api: float
    embed: float | None
    a_input: dict | None = None
    b_input: dict | None = None
    demoted: tuple[str, ...] = ()  # reasons (shape atoms) this pair is hidden from the default list; () = shown


def build_corpus(paths: list[str] | None = None) -> list[_SourcedFunc]:
    """Collect every src function with its fingerprint tokens AND source segment, in one parse pass."""
    funcs: list[_SourcedFunc] = []
    if paths:
        selected = scan.resolve_target_files(paths, changed=False, compare_branch="main",
                                             exclude=config.load_deadcode_config(layout.REPO_ROOT).exclude)
    else:
        python = layout.runtime_files()
        candidates = scan.resolve_target_files([], changed=False, compare_branch="main",
                                               exclude=config.load_deadcode_config(layout.REPO_ROOT).exclude)
        selected = [*python, *(path for path in candidates if path.suffix in javascript.SUFFIXES)]
    # Tests are repetitive by design and every other command skips them; explicit paths and JS test names bypassed the filter.
    selected = [path for path in selected if not (layout.is_test_path(path) or javascript.is_js_test_file(path))]
    for path in selected:
        if path.suffix in javascript.SUFFIXES:
            from deadcode_audit.overlap.js_collect import collect_functions_with_blind
            source = (layout.REPO_ROOT / path).read_bytes().decode("utf-8")
            try:
                funcs.extend(_SourcedFunc(record, text, blind_text)
                             for record, text, blind_text in collect_functions_with_blind(source, path))
            except SyntaxError:  # ai-slop: ignore[swallowed-exception] stderr warning + skip: one malformed file never aborts the audit
                print(f"warning: {path.as_posix()} does not parse; skipping overlap analysis", file=sys.stderr)
            continue
        source = layout.read_text(path)
        tree = safe_parse(source)
        if tree is None:
            # One malformed file must not crash the whole audit; warn and skip it.
            print(f"warning: {path.as_posix()} does not parse; skipping overlap analysis", file=sys.stderr)
            continue
        line_starts = _line_starts(source.encode("utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                tokens = tuple(clones.normalize_function(node))
                record = clones.FuncRecord(path, node.lineno, node.name, tokens, clones.semantic_signature(tokens),
                                           start_byte=line_starts[node.lineno - 1] + node.col_offset,
                                           end_byte=line_starts[node.end_lineno - 1] + node.end_col_offset,
                                           calls=clones.invocation_remainders(node, len(tokens)))
                # Fail-open: a None segment (rare, position-less node) -> "" -> deterministic-only for this fn.
                segment = ast.get_source_segment(source, node) or ""
                funcs.append(_SourcedFunc(record=record, source=segment, blind_source=blind.python_blind(segment) or "",
                                          effects=shape.python_effects(node)))
    return funcs


def _line_starts(raw: bytes) -> list[int]:
    """Byte offset of each line start, splitting on the same \\n, \\r\\n and \\r that ``ast`` counts."""
    return [0, *(match.end() for match in re.finditer(rb"\r\n|\r|\n", raw))]


def _combined(struct: float, api: float) -> float:
    return _W_STRUCT * struct + _W_API * api


def _input_identity(function: _SourcedFunc) -> dict:
    record = function.record
    raw = function.source.encode("utf-8")
    result = {"file": record.file_path.as_posix(), "line": record.line, "symbol": record.symbol,
              "language": record.language, "source_bytes": len(raw), "source_sha256": hashlib.sha256(raw).hexdigest()}
    if record.language != "python":
        result.update(column=record.column, start_byte=record.start_byte, end_byte=record.end_byte)
    return result


def _strict_same_file_containment(first: clones.FuncRecord, second: clones.FuncRecord) -> bool:
    """Return whether two valid same-file function source spans strictly contain one another (any language)."""
    if first.file_path != second.file_path:
        return False
    spans = (first.start_byte, first.end_byte, second.start_byte, second.end_byte)
    if any(type(offset) is not int for offset in spans):
        return False
    first_start, first_end, second_start, second_end = spans
    if min(spans) < 0 or first_start >= first_end or second_start >= second_end:
        return False
    contained = (first_start <= second_start and second_end <= first_end) or (
        second_start <= first_start and first_end <= second_end
    )
    return contained and spans[:2] != spans[2:]


def _glue_around(caller: clones.FuncRecord, callee: clones.FuncRecord, min_tokens: int) -> bool:
    """Whether ``caller`` invokes ``callee`` by name and keeps fewer than ``min_tokens`` of its own after the call is deleted."""
    name = callee.symbol.rsplit(".", 1)[-1]
    return any(callee_name == name and remainder < min_tokens for callee_name, remainder in caller.calls)


def _comparable(first: _SourcedFunc, second: _SourcedFunc, min_tokens: int) -> bool:
    """Pairs are compared within one language pool, never across strict same-file containment or call-site glue.

    A call-site pair is a function and a caller that is only glue around it (its own body, minus the invoking
    statement, is below the eligibility gate); a caller with its own substantial logic is still compared.
    """
    a, b = first.record, second.record
    return (a.language == b.language and not _strict_same_file_containment(a, b)
            and not _glue_around(a, b, min_tokens) and not _glue_around(b, a, min_tokens))


def _count_skipped_containment(funcs: list[_SourcedFunc], min_tokens: int) -> int:
    survivors = [function for function in funcs if len(function.record.tokens) >= min_tokens]
    return sum(
        _strict_same_file_containment(survivors[i].record, survivors[j].record)
        for i in range(len(survivors))
        for j in range(i + 1, len(survivors))
    )


def _informational(first: _SourcedFunc, second: _SourcedFunc) -> frozenset[str]:
    """JS/TS pass-1 pairs are informational: on the labelled corpus 1 of 24 was worth extracting (React render/callback shapes)."""
    return frozenset({"js-ts"}) if first.record.language != "python" else frozenset()


def _pair(first: _SourcedFunc, second: _SourcedFunc, combined: float, struct: float, api: float,
          embed: float | None, *, identities: bool = False) -> OverlapPair:
    return OverlapPair(
        first.record.file_path.as_posix(), first.record.line, first.record.symbol,
        second.record.file_path.as_posix(), second.record.line, second.record.symbol,
        round(combined, 3), round(struct, 3), round(api, 3), round(embed, 3) if embed is not None else None,
        _input_identity(first) if identities else None,
        _input_identity(second) if identities else None,
        tuple(sorted(first.effects | second.effects | _informational(first, second))),
    )


def _key(func: _SourcedFunc) -> tuple[str, int, str, int | None]:
    record = func.record
    return record.file_path.as_posix(), record.line, record.symbol, record.start_byte


def _pair_keys(pair: OverlapPair) -> frozenset[tuple[str, int, str, int | None]]:
    """Both endpoints of a pair as ``_key`` tuples (JS/TS endpoints carry their byte offset)."""
    first = pair.a_input or {"file": pair.a_file, "line": pair.a_line, "symbol": pair.a_symbol}
    second = pair.b_input or {"file": pair.b_file, "line": pair.b_line, "symbol": pair.b_symbol}
    return frozenset((d["file"], d["line"], d["symbol"], d.get("start_byte")) for d in (first, second))


def find_overlaps(
    funcs: list[_SourcedFunc],
    *,
    threshold: float,
    min_tokens: int,
    semantic_threshold: float = _SEMANTIC_THRESHOLD,
) -> list[OverlapPair]:
    """Pass 1: return ALL comparable function pairs scoring >= ``threshold`` (struct + api), ranked descending."""
    survivors = [f for f in funcs if len(f.record.tokens) >= min_tokens]
    mixed_metadata = any(f.record.language != "python" for f in funcs)
    pairs: list[OverlapPair] = []
    for i, first in enumerate(survivors):
        tokens_i, sem_i = first.record.tokens, first.record.semantic
        for second in survivors[i + 1 :]:
            if not _comparable(first, second, min_tokens):
                continue
            tokens_j, sem_j = second.record.tokens, second.record.semantic

            # Sound length pre-filter: skip only when the MAX possible combined score (api at its
            # ceiling of 1.0, struct at its SequenceMatcher upper bound 2*min/(a+b)) is below
            # threshold — so a pair that could pass is never dropped.
            shorter, longer = sorted((len(tokens_i), len(tokens_j)))
            struct_ceiling = (2 * shorter) / (shorter + longer) if (shorter + longer) else 0.0
            if _W_API + _W_STRUCT * struct_ceiling < threshold:
                continue

            api = clones.jaccard(sem_i, sem_j)
            if api < semantic_threshold:
                continue
            struct = clones.clone_similarity(list(tokens_i), list(tokens_j))
            combined = _combined(struct, api)
            if combined >= threshold:
                pairs.append(_pair(first, second, combined, struct, api, None, identities=mixed_metadata))
    pairs.sort(key=lambda p: p.combined, reverse=True)
    return pairs


def _cosine_matrix(survivors: list[_SourcedFunc], embed_fn: EmbedFn, embed_min_tokens: int):
    """Pairwise cosine of the survivors; a function is not its own neighbour and incomparable pairs are masked to -2."""
    vectors = embed_fn([f.source for f in survivors])  # L2-normalized rows (np.ndarray)
    matrix = vectors @ vectors.T  # dot == cosine because rows are unit-norm
    matrix[range(len(survivors)), range(len(survivors))] = -2.0
    for i, first in enumerate(survivors):  # no neighbours across language pools or strict JS/TS containment
        for j in range(i + 1, len(survivors)):
            if not _comparable(first, survivors[j], embed_min_tokens):
                matrix[i, j] = matrix[j, i] = -2.0
    return matrix


def _nearest_unreported(matrix, survivors: list[_SourcedFunc], known: list[OverlapPair], *, topk: int, cosine_floor: float) -> list[tuple[int, int]]:
    """Index pairs among each function's top-``topk`` neighbours that clear the cosine floor and pass 1 did not report."""
    nearest = (-matrix).argsort(axis=1)[:, : min(topk, len(survivors) - 1)]
    reported = {_pair_keys(p) for p in known}
    chosen: list[tuple[int, int]] = []
    seen: set[tuple[int, int]] = set()
    for i, row in enumerate(nearest):
        for low, high in ((min(i, int(j)), max(i, int(j))) for j in row):
            if (low, high) in seen:
                continue
            seen.add((low, high))
            # -2.0 marks "not comparable"; below the measured background floor is not worth a reader's time
            if matrix[low, high] <= -2.0 or matrix[low, high] < cosine_floor:
                continue
            if frozenset((_key(survivors[low]), _key(survivors[high]))) not in reported:
                chosen.append((low, high))
    return chosen


def find_embed_candidates(
    funcs: list[_SourcedFunc],
    *,
    min_tokens: int,
    embed_fn: EmbedFn,
    known: list[OverlapPair],
    topk: int = _EMBED_TOPK,
    identifier_blind: bool = True,
    embed_min_tokens: int = _EMBED_MIN_TOKENS,
    cosine_floor: float = _EMBED_COSINE_FLOOR,
) -> list[OverlapPair]:
    """Pass 2 (embed-only): top-``topk`` cosine neighbours of each function that pass 1 did not report.

    Ranked by cosine, descending. ``combined``/``struct``/``api`` are the pass-1 sub-scores of the pair
    (it fell below threshold or was removed by the api gate), shown for context only. With ``identifier_blind``
    (and blind source text on the functions) the candidate list is first cut by the blind-cosine median rule
    (``_blind_median_cut``); the reported ``embed`` stays the plain cosine.
    """
    del min_tokens  # pass 2 is not a token-count matcher: see _EMBED_MIN_TOKENS
    survivors = [f for f in funcs if len(f.record.tokens) >= embed_min_tokens and f.source.strip()]
    if len(survivors) < 2:
        return []
    matrix = _cosine_matrix(survivors, embed_fn, embed_min_tokens)
    mixed_metadata = any(f.record.language != "python" for f in funcs)
    chosen = _nearest_unreported(matrix, survivors, known, topk=topk, cosine_floor=cosine_floor)
    if identifier_blind and any(f.blind_source for f in survivors):
        chosen = _blind_median_cut(chosen, survivors, embed_fn)
    pairs: list[OverlapPair] = []
    for low, high in chosen:
        first, second = survivors[low], survivors[high]
        api = clones.jaccard(first.record.semantic, second.record.semantic)
        struct = clones.clone_similarity(list(first.record.tokens), list(second.record.tokens))
        pairs.append(_pair(first, second, _combined(struct, api), struct, api, float(matrix[low, high]),
                           identities=mixed_metadata))
    pairs.sort(key=lambda p: p.embed or 0.0, reverse=True)
    return pairs


def _blind_median_cut(chosen: list[tuple[int, int]], survivors: list[_SourcedFunc],
                      embed_fn: EmbedFn) -> list[tuple[int, int]]:
    """RULE: keep a candidate pair iff the cosine of its identifier-blind texts is >= the MEDIAN of that cosine
    over the whole candidate list (computed before the ``--top`` cut, no fixed number). Empty blind text -> plain source."""
    if not chosen:
        return chosen
    vectors = embed_fn([f.blind_source or f.source for f in survivors], text_transform=blind.BLIND_ID)
    scores = [float(vectors[low] @ vectors[high]) for low, high in chosen]
    median = statistics.median(scores)
    return [pair for pair, score in zip(chosen, scores, strict=True) if score >= median]


def _pair_line(pair: OverlapPair) -> str:
    embed_str = str(pair.embed) if pair.embed is not None else "n/a"
    tag = f"  (demoted: {', '.join(pair.demoted)})" if pair.demoted else ""
    return (
        f"  {pair.combined:<6} {pair.a_file}:{pair.a_line} '{pair.a_symbol}'  <->  "
        f"{pair.b_file}:{pair.b_line} '{pair.b_symbol}'   "
        f"[struct {pair.struct} api {pair.api} embed {embed_str}]{tag}"
    )


def _render_human(pairs: list[OverlapPair], embed_pairs: list[OverlapPair], *, embed_active: bool, threshold: float,
                  model: str, demoted: int = 0) -> str:
    detail = f"pass 2 model {model}" if embed_active else "pass 1 only, embed n/a"
    hidden = f"; {demoted} demoted pair(s) hidden, --all lists them" if demoted else ""
    lines = [f"overlaps audit: {len(pairs)} pair(s) >= {threshold}  ({detail}{hidden})"]
    lines += [_pair_line(p) for p in pairs] or ["  no overlapping pairs above threshold"]
    if embed_active:
        lines.append(f"embedding candidates not in pass 1: {len(embed_pairs)}  (ranked by cosine)")
        lines += [_pair_line(p) for p in embed_pairs] or ["  none"]
    return "\n".join(lines)


def _pair_json(p: OverlapPair) -> dict[str, object]:
    return {
        "a": p.a_input or {"file": p.a_file, "line": p.a_line, "symbol": p.a_symbol},
        "b": p.b_input or {"file": p.b_file, "line": p.b_line, "symbol": p.b_symbol},
        "combined": p.combined,
        "struct": p.struct,
        "api": p.api,
        "embed": p.embed,
        "demoted": list(p.demoted),
    }


def _load_embedder(model: str) -> EmbedFn | None:
    """Pass-2 embedder, or None (with ONE warning line) when the model or its extras are unavailable."""
    from deadcode_audit.overlap import overlap_embed

    try:
        return overlap_embed.get_embedder(model)
    except Exception as error:  # noqa: BLE001 - any load failure (e.g. transformers 5.x) falls back to pass 1
        _warn_embed_skipped(model, error)
        return None


def _warn_embed_skipped(model: str, error: Exception) -> None:
    reason = (str(error).splitlines() or [""])[0]
    print(f"warning: embedding pass skipped, {model} unavailable ({type(error).__name__}: {reason}); "
          "showing deterministic pass 1 only (install with `uv sync --extra embeddings`; the pinned CodeSage "
          "remote code needs transformers <5)", file=sys.stderr)


def _language_payload(corpus: list[_SourcedFunc], *, min_tokens: int, embed_active: bool) -> dict[str, object]:
    """Extra JSON keys, present only when the corpus holds non-Python functions."""
    embedded = [f for f in corpus if embed_active and len(f.record.tokens) >= min_tokens]
    return {
        "functions_by_language": dict(Counter(f.record.language for f in corpus)),
        "comparison_pools": "within-language; JavaScript and TypeScript share javascript",
        "pairs_skipped_same_file_containment": _count_skipped_containment(corpus, min_tokens),
        "function_inputs": [
            {**_input_identity(f), "tokens": len(f.record.tokens),
             "eligible": len(f.record.tokens) >= min_tokens,
             "embedded": embed_active and len(f.record.tokens) >= min_tokens}
            for f in corpus
        ],
        "embedded_by_language": dict(Counter(f.record.language for f in embedded)),
    }


def _json_payload(corpus, listings: tuple[list, list, list, list], info: dict) -> dict[str, object]:
    """``listings`` is ``(listed pairs, listed embed pairs, all pairs, all embed pairs)``; ``info`` the run settings."""
    pairs, embed_pairs, all_pairs, all_embed = listings
    embed_active = info["embed_active"]
    payload: dict[str, object] = {
        "threshold": info["threshold"],
        "model": info["model"],
        "embed_active": embed_active,
        "count": len(pairs),
        "pairs": [_pair_json(p) for p in pairs],
        "embed_count": len(embed_pairs),
        "embed_pairs": [_pair_json(p) for p in embed_pairs],
        "functions_scanned": len(corpus),
        "functions_embedded": info["eligible"] if embed_active else 0,
        "functions_compared": info["eligible"],
        "pairs_above_threshold": len(all_pairs),
        "pairs_demoted_hidden": info["demoted_total"],
        "embed_pairs_total": len(all_embed),
        "identifier_blind": info["identifier_blind"],
        "min_tokens": info["min_tokens"],
    }
    if embed_active:
        from deadcode_audit.overlap import overlap_embed

        payload["embedding"] = overlap_embed.model_metadata()
    if any(f.record.language != "python" for f in corpus):
        payload.update(_language_payload(corpus, min_tokens=info["min_tokens"], embed_active=embed_active))
    return payload


def run(*, threshold: float, top: int, min_tokens: int, no_embed: bool, model: str, as_json: bool,
        paths: list[str] | None = None, show_all: bool = False) -> int:
    """Build the corpus, run pass 1 (+ pass 2 unless ``no_embed``/unavailable), render, ALWAYS return 0."""
    corpus = build_corpus(paths)  # before the model load: a parse refusal must not pay for it
    if not corpus:
        raise ValueError("No executable functions found in selected source roots")
    eligible = sum(len(f.record.tokens) >= min(min_tokens, _EMBED_MIN_TOKENS) for f in corpus)
    if not eligible:
        raise ValueError("No functions meet min_tokens; no comparisons performed")
    embed_fn = None if no_embed else _load_embedder(model)
    all_pairs = find_overlaps(corpus, threshold=threshold, min_tokens=min_tokens)
    all_embed: list[OverlapPair] = []
    # Identifier-blind median cut is now OFF by default: measured 27.11.2026, with the 0.80 cosine floor in place it
    # dropped 15 of 37 recoverable planted type-4 clones (22 vs 37 of 40) and saved little noise (25 vs 49 pairs of
    # which 37 true). It was a proxy for "are these really similar"; the absolute floor now does that job directly.
    # DEADCODE_BLIND_CUT=1 re-enables it for comparison.
    use_blind = bool(os.environ.get("DEADCODE_BLIND_CUT"))
    if embed_fn is not None:
        try:
            all_embed = find_embed_candidates(corpus, min_tokens=min_tokens, embed_fn=embed_fn, known=all_pairs,
                                              identifier_blind=use_blind,
                                              embed_min_tokens=min(min_tokens, _EMBED_MIN_TOKENS))
        except Exception as error:  # noqa: BLE001 - a failing model run also falls back to pass 1
            _warn_embed_skipped(model, error)
            embed_fn = None
    listed, listed_embed = ((all_pairs, all_embed) if show_all
                            else ([p for p in all_pairs if not p.demoted], [p for p in all_embed if not p.demoted]))
    demoted_total = (len(all_pairs) - len(listed)) + (len(all_embed) - len(listed_embed))
    pairs, embed_pairs = (listed[:top], listed_embed[:top]) if top > 0 else (listed, listed_embed)
    embed_active = embed_fn is not None
    if as_json:
        payload = _json_payload(
            corpus, (pairs, embed_pairs, all_pairs, all_embed),
            {"threshold": threshold, "min_tokens": min_tokens, "model": model if embed_active else None,
             "embed_active": embed_active, "eligible": eligible, "identifier_blind": embed_active and use_blind,
             "demoted_total": demoted_total},
        )
        print(json.dumps(payload, indent=2))
    else:
        print(_render_human(pairs, embed_pairs, embed_active=embed_active, threshold=threshold, model=model,
                                demoted=demoted_total))
    return 0
