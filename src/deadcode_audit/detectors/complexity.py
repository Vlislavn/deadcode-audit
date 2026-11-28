"""Complexity / size detectors: oversized functions, oversized files, deep nesting, param bloat.

A fifth, advisory rule (``query-with-effects``) flags query-named functions that write (CQS).

These four rules encode *structural* maintainability principles that AI-generated code routinely
violates: monolithic functions, sprawling files, arrow-shaped nesting, and parameter-list bloat.
Every threshold is a module-level constant (tunable, not an inline magic literal), and every rule is
biased toward false negatives — when a measurement is ambiguous we under-count rather than over-flag.

The ``function-too-long`` measurement is *logical*: it counts only the body source lines that carry
real code, excluding the signature, the docstring, blank lines, and comment-only lines. That way a
function that is long only because it is well-documented or spaced out is not penalised — the rule
fires on genuine logic volume, not on prose.
"""

from __future__ import annotations

import ast
import io
import re
import tokenize
from typing import TYPE_CHECKING

from deadcode_audit.diagnostic import (
    ENGINE_CODE_QUALITY,
    Diagnostic,
    RuleSpec,
    Severity,
    diagnostic_from_spec,
)
from deadcode_audit.framework import string_constant

if TYPE_CHECKING:
    from deadcode_audit.framework import FileContext

# --- Tunable thresholds (module-level constants, never inline magic literals) ---

FUNCTION_MAX_LINES = 40  # logical body lines (excl. signature/docstring/blank/comment-only)
FILE_MAX_LINES = (
    500  # total physical lines — aligned to the source monorepo's own file-size gate (scripts/check_file_size.py, 500 SLOC)
)
MAX_NESTING = 4  # control-flow nesting depth (if/for/while/with/try bodies)
MAX_PARAMS = 6  # required parameters (excl. self/cls, *args/**kwargs, bare * and /, and defaulted params)

# Statement node types whose *body* (and handlers/orelse/finalbody) introduce a new nesting level.
_NESTING_STMTS: tuple[type[ast.stmt], ...] = (
    ast.If,
    ast.For,
    ast.AsyncFor,
    ast.While,
    ast.With,
    ast.AsyncWith,
    ast.Try,
    ast.TryStar,  # ``except*`` groups (3.11+): the same nesting shape as a plain ``try``
    ast.Match,  # each ``match`` arm body introduces a level, like an ``if`` branch
)

_FUNC_TYPES: tuple[type[ast.stmt], ...] = (ast.FunctionDef, ast.AsyncFunctionDef)


SPEC_FUNCTION_TOO_LONG = RuleSpec(
    rule="code-quality/function-too-long",
    engine=ENGINE_CODE_QUALITY,
    default_severity=Severity.WARNING,
    category="Complexity",
    help=(
        f"Function body exceeds {FUNCTION_MAX_LINES} logical lines. Extract cohesive sub-steps into "
        "named helpers so each function does one thing."
    ),
    style=True,
)

SPEC_FILE_TOO_LARGE = RuleSpec(
    rule="code-quality/file-too-large",
    engine=ENGINE_CODE_QUALITY,
    default_severity=Severity.WARNING,
    category="Complexity",
    help=(f"File exceeds {FILE_MAX_LINES} lines. Split it into focused modules grouped by responsibility."),
    style=True,
)

SPEC_DEEP_NESTING = RuleSpec(
    rule="code-quality/deep-nesting",
    engine=ENGINE_CODE_QUALITY,
    default_severity=Severity.WARNING,
    category="Complexity",
    help=(
        f"Control-flow nesting deeper than {MAX_NESTING}. Flatten with early returns, guard clauses, "
        "or extracted helpers."
    ),
)

SPEC_TOO_MANY_PARAMS = RuleSpec(
    rule="code-quality/too-many-params",
    engine=ENGINE_CODE_QUALITY,
    default_severity=Severity.WARNING,
    category="Complexity",
    help=(
        f"Function takes more than {MAX_PARAMS} required parameters. Group related arguments into a "
        "dataclass / options object, or supply sensible defaults."
    ),
)

SPEC_QUERY_WITH_EFFECTS = RuleSpec(
    rule="code-quality/query-with-effects",
    engine=ENGINE_CODE_QUALITY,
    default_severity=Severity.WARNING,
    category="Complexity",
    help=(
        "A function named like a query (get_/is_/has_/can_/find_/read_/check_/list_/load_) performs a "
        "write (DB write, commit, file write/unlink, HTTP mutation, record_/save_/persist_ call). "
        "Separate the command from the query, or rename it (e.g. get_or_*, ensure_*)."
    ),
)

rules: tuple[RuleSpec, ...] = (
    SPEC_FUNCTION_TOO_LONG,
    SPEC_FILE_TOO_LARGE,
    SPEC_DEEP_NESTING,
    SPEC_TOO_MANY_PARAMS,
    SPEC_QUERY_WITH_EFFECTS,
)

# --- query-with-effects vocabulary (command-query separation) ---
_QUERY_NAME = re.compile(r"(get|is|has|can|find|read|check|list|load)_")
_MEMOIZING_NAME = re.compile(r"(get_or_|ensure_)|_or_compute")  # justified lazy-create / cache-fill
_WRITE_CALL_NAME = re.compile(r"(record|save|persist|append|insert)_|write_\w*_atomic|atomic_write|write_json|dump_json")
_WRITE_SQL = re.compile(r"\s*(insert|update|delete|replace)\b", re.IGNORECASE)
_WRITE_ATTRS = frozenset({"commit", "write_text", "write_bytes", "unlink"})
_HTTP_VERBS = frozenset({"post", "put", "delete", "patch"})
_HTTP_RECEIVERS = frozenset({"requests", "httpx", "session", "client", "http"})
_WRITE_MODE_CHARS = frozenset("wax")


# Token types that carry no code: structural/whitespace markers and comments. A physical line whose
# only tokens are in this set (or which has no tokens at all) is blank-or-comment, not a code line.
_NON_CODE_TOKENS: frozenset[int] = frozenset(
    {
        tokenize.NEWLINE,
        tokenize.NL,
        tokenize.INDENT,
        tokenize.DEDENT,
        tokenize.COMMENT,
        tokenize.ENCODING,
        tokenize.ENDMARKER,
    }
)


def _codeful_line_numbers(source: str) -> frozenset[int]:
    """Return the 1-based line numbers that carry real code (not blank, not comment-only).

    Driven by :mod:`tokenize` rather than text matching, so a ``#`` inside a string literal is part
    of a STRING token (codeful) and a real comment is a COMMENT token (non-code) — the two can never
    be confused. A blank line emits only NL; a comment-only line emits only COMMENT(+NL). Interior
    lines of a multi-line string carry no token of their own, so they are conservatively *not*
    counted as code (under-count bias, never over-count).
    """
    codeful: set[int] = set()
    readline = io.StringIO(source).readline
    for tok in tokenize.generate_tokens(readline):
        if tok.type in _NON_CODE_TOKENS:
            continue
        codeful.add(tok.start[0])
    return frozenset(codeful)


def _docstring_lineset(func: ast.FunctionDef | ast.AsyncFunctionDef) -> set[int]:
    """Return the physical line numbers occupied by ``func``'s docstring, if any (else empty)."""
    if not func.body:
        return set()
    first = func.body[0]
    if (
        isinstance(first, ast.Expr)
        and isinstance(first.value, ast.Constant)
        and isinstance(first.value.value, str)
        and first.end_lineno is not None
    ):
        return set(range(first.lineno, first.end_lineno + 1))
    return set()


def _logical_body_lines(func: ast.FunctionDef | ast.AsyncFunctionDef, codeful_lines: frozenset[int]) -> int:
    """Count the function's logical body lines.

    EXCLUDES the signature (we start from the first body statement, so a multi-line ``def`` header is
    never counted) and the decorator lines above it (decorators are not attributed to the function —
    part of the module's documented under-count bias), the leading docstring, blank lines, and
    comment-only lines (the latter two are excluded because they are absent from ``codeful_lines``).
    ``async def`` is handled identically because both node types share the ``body`` attribute.

    Lines belonging to a *nested* ``def``/``class`` are intentionally still counted toward the
    enclosing function's length (a function that inlines a large helper is genuinely long as written,
    matching standard function-length linters). The nested scope is *also* measured independently
    when :func:`detect` walks to it, so each over-long scope is reported on its own line.
    """
    if not func.body:
        return 0
    body_start = func.body[0].lineno
    last = func.body[-1]
    body_end = last.end_lineno if last.end_lineno is not None else last.lineno
    docstring_lines = _docstring_lineset(func)
    return sum(
        1 for lineno in range(body_start, body_end + 1) if lineno in codeful_lines and lineno not in docstring_lines
    )


def _required_param_count(func: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    """Count REQUIRED parameters, the principled way.

    Excludes ``self``/``cls`` (only when first positional), ``*args``/``**kwargs``, the bare ``*``/``/``
    separators (these never appear in ``args``/``kwonlyargs`` so they are excluded structurally), and
    any parameter carrying a default. Positional defaults bind to the *trailing* positional params;
    keyword-only defaults are keyed by name in ``kw_defaults`` (a ``None`` slot means "required").
    """
    a = func.args
    positional = a.posonlyargs + a.args
    # Drop a leading self/cls only when it is the very first positional parameter (method receiver).
    if positional and positional[0].arg in ("self", "cls"):
        positional = positional[1:]
    # The last len(defaults) positional params have defaults -> not required.
    num_pos_defaults = len(a.defaults)
    required_positional = positional[: len(positional) - num_pos_defaults] if num_pos_defaults else positional
    required = len(required_positional)
    # Keyword-only: required iff its kw_defaults slot is None.
    for default in a.kw_defaults:
        if default is None:
            required += 1
    return required


def _check_function_length(
    func: ast.FunctionDef | ast.AsyncFunctionDef,
    ctx: FileContext,
    codeful_lines: frozenset[int],
) -> Diagnostic | None:
    """Emit ``function-too-long`` when the logical body exceeds :data:`FUNCTION_MAX_LINES`."""
    logical = _logical_body_lines(func, codeful_lines)
    if logical > FUNCTION_MAX_LINES:
        return diagnostic_from_spec(
            SPEC_FUNCTION_TOO_LONG,
            file_path=ctx.path.as_posix(),
            line=func.lineno,
            message=f"function '{func.name}' is too long ({logical} logical lines)",
            detail=f"{logical} lines",
        )
    return None


def _check_too_many_params(func: ast.FunctionDef | ast.AsyncFunctionDef, ctx: FileContext) -> Diagnostic | None:
    """Emit ``too-many-params`` when required parameters exceed :data:`MAX_PARAMS`."""
    required = _required_param_count(func)
    if required > MAX_PARAMS:
        return diagnostic_from_spec(
            SPEC_TOO_MANY_PARAMS,
            file_path=ctx.path.as_posix(),
            line=func.lineno,
            message=f"function '{func.name}' has too many required parameters ({required})",
            detail=f"{required} params",
        )
    return None


def _own_calls(func: ast.FunctionDef | ast.AsyncFunctionDef) -> list[ast.Call]:
    """Calls in ``func``'s own body, not descending into nested defs/lambdas/classes (own scope each)."""
    calls: list[ast.Call] = []
    stack: list[ast.AST] = list(func.body)
    while stack:
        node = stack.pop()
        if isinstance(node, (*_FUNC_TYPES, ast.ClassDef, ast.Lambda)):
            continue
        if isinstance(node, ast.Call):
            calls.append(node)
        stack.extend(ast.iter_child_nodes(node))
    return sorted(calls, key=lambda c: (c.lineno, c.col_offset))


def _writes_mode(mode: ast.expr | None) -> bool:
    return bool(_WRITE_MODE_CHARS & set(string_constant(mode) or ""))


def _name_effect(call: ast.Call, name: str) -> str | None:
    if name == "open":
        kw_mode = next((k.value for k in call.keywords if k.arg == "mode"), None)
        return "open(..., write mode)" if _writes_mode(call.args[1] if len(call.args) > 1 else kw_mode) else None
    return f"{name}()" if _WRITE_CALL_NAME.match(name) else None


def _attribute_effect(call: ast.Call, f: ast.Attribute) -> str | None:
    holder = f.value
    receiver = holder.id if isinstance(holder, ast.Name) else holder.attr if isinstance(holder, ast.Attribute) else ""
    first = call.args[0] if call.args else None
    if f.attr in ("execute", "executemany"):
        return f".{f.attr}(write SQL)" if first is not None and _WRITE_SQL.match(string_constant(first) or "") else None
    if f.attr == "open":  # Path.open(mode)
        return ".open(write mode)" if first is not None and _writes_mode(first) else None
    if f.attr in _HTTP_VERBS:
        return f"{receiver}.{f.attr}()" if receiver.lower() in _HTTP_RECEIVERS else None
    return f".{f.attr}()" if f.attr in _WRITE_ATTRS or _WRITE_CALL_NAME.match(f.attr) else None


def _write_effect(call: ast.Call) -> str | None:
    """Name the write effect ``call`` performs, or None (anything ambiguous is not an effect)."""
    f = call.func
    if isinstance(f, ast.Name):
        return _name_effect(call, f.id)
    return _attribute_effect(call, f) if isinstance(f, ast.Attribute) else None


def _delegated_write(call: ast.Call) -> str | None:
    """A write-named function handed to another call as a callback (``to_thread(record_slate, ...)``)."""
    for arg in call.args:
        ref = arg.id if isinstance(arg, ast.Name) else arg.attr if isinstance(arg, ast.Attribute) else ""
        if _WRITE_CALL_NAME.match(ref):
            return f"{ref} passed as callback"
    return None


def _check_query_with_effects(func: ast.FunctionDef | ast.AsyncFunctionDef, ctx: FileContext) -> Diagnostic | None:
    """Emit ``query-with-effects`` when a query-named function performs a write (first effect cited)."""
    name = func.name
    if name.startswith("__") and name.endswith("__"):
        return None
    bare = name.lstrip("_")
    if not _QUERY_NAME.match(bare) or _MEMOIZING_NAME.search(bare):
        return None
    for call in _own_calls(func):
        effect = _write_effect(call) or _delegated_write(call)
        if effect is not None:
            return diagnostic_from_spec(
                SPEC_QUERY_WITH_EFFECTS,
                file_path=ctx.path.as_posix(),
                line=func.lineno,
                message=f"query-named function '{name}' performs a write effect",
                detail=effect,
            )
    return None


def _is_elif(outer: ast.If) -> ast.If | None:
    """Return the chained ``elif`` ``If`` node when ``outer``'s ``orelse`` is an ``elif``, else None.

    ``elif`` desugars to ``If(orelse=[If(...)])``. A *true* ``elif`` is a sibling branch (same nesting
    level), whereas an explicit ``else:`` followed by an indented ``if`` is one level deeper. The two
    are distinguished by column: a chained ``elif`` shares the outer ``If``'s ``col_offset``; an
    ``else: <newline> if`` is indented further. Treating ``elif`` as a sibling is the guard that keeps
    a long ``if/elif/elif...`` ladder from being mistaken for deep nesting.
    """
    if len(outer.orelse) == 1 and isinstance(outer.orelse[0], ast.If):
        inner = outer.orelse[0]
        if inner.col_offset == outer.col_offset:
            return inner
    return None


def _if_chain_bodies(node: ast.If) -> list[list[ast.stmt]]:
    """Every branch body of an ``if/elif/else`` chain (the trailing ``else`` last; empty suites are filtered by the caller)."""
    bodies = [node.body]
    chained = _is_elif(node)
    while chained is not None:
        bodies.append(chained.body)
        node, chained = chained, _is_elif(chained)
    bodies.append(node.orelse)
    return bodies


def _nesting_bodies(stmt: ast.stmt) -> list[list[ast.stmt]]:
    """Return every nested suite of a control-flow statement that genuinely adds one level.

    For an ``if/elif/else`` ladder the whole chain is one construct: every branch body (the ``if``
    body, each chained ``elif`` body, and the trailing ``else``) is exactly ONE level deeper — the
    chain links between them do not stack depth. For ``try``/``except*`` we include ``finally`` and
    every handler; loops/``with`` include their ``body`` and any real ``else``; ``match`` includes
    every case-arm body.
    """
    if isinstance(stmt, ast.If):
        return [b for b in _if_chain_bodies(stmt) if b]
    bodies = []
    for attr in ("body", "orelse", "finalbody"):
        suite = getattr(stmt, attr, None)
        if suite:
            bodies.append(suite)
    for handler in getattr(stmt, "handlers", []) or []:
        if handler.body:
            bodies.append(handler.body)
    for case in getattr(stmt, "cases", []) or []:  # ``match`` case arms (match_case bodies)
        if case.body:
            bodies.append(case.body)
    return [b for b in bodies if b]


def _deepest_nesting(body: list[ast.stmt], depth: int) -> tuple[int, ast.stmt | None]:
    """Recursively find the maximum control-flow nesting depth and its deepest offending statement.

    Only the *bodies* of control-flow statements (``if``/``for``/``while``/``with``/``try``, plus a
    real ``else``/``finally`` and each ``except``) add a level. A function whose statements are flat
    siblings therefore stays at depth 1 no matter how many there are — the deliberate guard against
    flagging long-but-flat code as deeply nested. A long ``if/elif`` ladder likewise stays flat (see
    :func:`_nesting_bodies`). A nested ``def``/``class`` resets to its own scope (measured
    independently when :func:`detect` walks to it).
    """
    best: tuple[int, ast.stmt | None] = (depth, None)
    for stmt in body:
        if not isinstance(stmt, _NESTING_STMTS):
            continue  # a nested def/class is analysed independently, not as deeper nesting here
        for child_body in _nesting_bodies(stmt):
            child_depth, child_node = _deepest_nesting(child_body, depth + 1)
            if child_depth > best[0]:
                best = (child_depth, child_node if child_node is not None else stmt)
    return best


def _check_deep_nesting(func: ast.FunctionDef | ast.AsyncFunctionDef, ctx: FileContext) -> Diagnostic | None:
    """Emit ``deep-nesting`` when a function's control-flow depth exceeds :data:`MAX_NESTING`."""
    depth, node = _deepest_nesting(func.body, 1)
    if depth > MAX_NESTING and node is not None:
        return diagnostic_from_spec(
            SPEC_DEEP_NESTING,
            file_path=ctx.path.as_posix(),
            line=node.lineno,
            message=f"control-flow nesting is too deep (depth {depth})",
            detail=f"depth {depth}",
        )
    return None


def detect(ctx: FileContext) -> list[Diagnostic]:
    """Run all complexity rules over one file context."""
    diagnostics: list[Diagnostic] = []

    # file-too-large: emit once at line 1 when the physical line count exceeds the cap.
    total_lines = len(ctx.lines)
    if total_lines > FILE_MAX_LINES:
        diagnostics.append(
            diagnostic_from_spec(
                SPEC_FILE_TOO_LARGE,
                file_path=ctx.path.as_posix(),
                line=1,
                message=f"file is too large ({total_lines} lines)",
                detail=f"{total_lines} lines",
            )
        )

    # Per-function rules: every function/method anywhere in the tree, each scope analysed independently.
    codeful_lines = _codeful_line_numbers(ctx.source)
    for node in ast.walk(ctx.tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for finding in (
            _check_function_length(node, ctx, codeful_lines),
            _check_too_many_params(node, ctx),
            _check_deep_nesting(node, ctx),
            None if ctx.is_test_file else _check_query_with_effects(node, ctx),
        ):
            if finding is not None:
                diagnostics.append(finding)

    return diagnostics
