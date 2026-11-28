"""``code-quality/cognitive-complexity``: SonarSource cognitive complexity (the metric ``gocognit`` ports to Go).

Advisory (info), threshold :data:`COGNITIVE_MAX`. A control-flow structure costs ``1 + nesting``;
``elif``/``else`` cost ``1`` without the nesting penalty; every *sequence* of ``and``/``or`` costs ``1``;
each caught exception costs ``1 + nesting``; ``break``/``continue`` cost ``1``. Nested functions and classes
are scored on their own, as the length and nesting rules treat them.

Measured 2026-11-29 (round 46): the same metric is what ``sloppylint``/``gocognit`` and Sonar compute, and
``deep-nesting`` agreed with it on every sampled function — so this rule is the cumulative view, not a
second opinion on depth.
"""

from __future__ import annotations

import ast
from typing import TYPE_CHECKING

from deadcode_audit.diagnostic import ENGINE_CODE_QUALITY, Diagnostic, RuleSpec, Severity, diagnostic_from_spec

if TYPE_CHECKING:
    from deadcode_audit.framework import FileContext

COGNITIVE_MAX = 25

SPEC_COGNITIVE_COMPLEXITY = RuleSpec(
    rule="code-quality/cognitive-complexity",
    engine=ENGINE_CODE_QUALITY,
    default_severity=Severity.INFO,
    category="Complexity",
    help=(
        f"Cognitive complexity (SonarSource / gocognit) above {COGNITIVE_MAX}. Each branch, loop, caught "
        "exception, sequence of logical operators and nested level adds a point, so arrow-shaped logic "
        "scores high even inside a short function. Flatten with guard clauses and extracted helpers."
    ),
)

rules: tuple[RuleSpec, ...] = (SPEC_COGNITIVE_COMPLEXITY,)

_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


class _Scorer:
    def __init__(self) -> None:
        self.score = 0
        self._nesting = 0

    def body(self, statements: list[ast.stmt]) -> None:
        for statement in statements:
            self._statement(statement)

    def _statement(self, node: ast.stmt) -> None:
        match node:
            case ast.FunctionDef() | ast.AsyncFunctionDef() | ast.ClassDef():
                return  # nested scopes are scored on their own
            case ast.If():
                self._if(node)
            case ast.For() | ast.AsyncFor() | ast.While() | ast.Match():
                self._structure(node)
            case ast.With() | ast.AsyncWith():
                self._expressions([item.context_expr for item in node.items])  # not a branch: no increment
                self._nested(node.body)
            case ast.Try() | ast.TryStar():
                self._try(node)
            case ast.Break() | ast.Continue():
                self.score += 1
            case _:
                self._expressions([node])

    def _structure(self, node: ast.For | ast.AsyncFor | ast.While | ast.Match) -> None:
        self.score += 1 + self._nesting
        if isinstance(node, ast.Match):
            for case in node.cases:
                self._nested(case.body)
            return
        self._expressions([node.test if isinstance(node, ast.While) else node.iter])
        self._nested(node.body)
        self._nested(node.orelse)

    def _if(self, node: ast.If) -> None:
        self.score += 1 + self._nesting
        self._expressions([node.test])
        self._nested(node.body)
        orelse = node.orelse
        while len(orelse) == 1 and isinstance(orelse[0], ast.If):
            self.score += 1  # elif: a flat chain, not a deeper branch
            self._expressions([orelse[0].test])
            self._nested(orelse[0].body)
            orelse = orelse[0].orelse
        if orelse:
            self.score += 1
            self._nested(orelse)

    def _try(self, node: ast.Try | ast.TryStar) -> None:
        self._expressions(node.body)
        if node.handlers:
            self.score += 1 + self._nesting
        for handler in node.handlers:
            self._nested(handler.body)
        self._nested(node.orelse)
        self._nested(node.finalbody)

    def _nested(self, statements: list[ast.stmt]) -> None:
        self._nesting += 1
        try:
            self.body(statements)
        finally:
            self._nesting -= 1

    def _expressions(self, nodes: list[ast.AST]) -> None:
        """Count ``and``/``or`` sequences and ternaries, never inside nested scopes."""
        pending = list(nodes)
        while pending:
            node = pending.pop()
            if isinstance(node, (*_SCOPES, ast.Lambda)):
                continue
            if isinstance(node, ast.BoolOp):
                self.score += 1  # one point per *sequence*, not per operand
            elif isinstance(node, ast.IfExp):
                self.score += 1 + self._nesting
            pending.extend(ast.iter_child_nodes(node))


def cognitive_complexity(func: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    scorer = _Scorer()
    scorer.body(func.body)
    return scorer.score


def detect(ctx: FileContext) -> list[Diagnostic]:
    findings: list[Diagnostic] = []
    for node in ast.walk(ctx.tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        score = cognitive_complexity(node)
        if score > COGNITIVE_MAX:
            findings.append(
                diagnostic_from_spec(
                    SPEC_COGNITIVE_COMPLEXITY,
                    file_path=ctx.path.as_posix(),
                    line=node.lineno,
                    message=f"function '{node.name}' has cognitive complexity {score}",
                    detail=f"score {score}",
                )
            )
    return findings
