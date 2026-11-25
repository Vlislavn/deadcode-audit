"""Effect shape of a Python function, for demoting look-alike overlap pairs that are not worth extracting.

RULE (a shape, not a list of project names): two functions that merely *share scaffolding* around a database call, an
HTTP call, an argparse registration, or an ``await`` are usually different code that
looks alike. Such pairs are reported as *demoted* (hidden unless ``--all``), not dropped. Atoms (a pair is demoted when
EITHER body has one):

- ``sql``: a DB-API (PEP 249) cursor/connection call: ``execute``, ``executemany``, ``executescript``,
  ``fetchone``, ``fetchmany``, ``fetchall``, or any ``sqlite3`` reference.
- ``http``: any reference to an HTTP client module (``requests``, ``httpx``, ``aiohttp``, ``urllib``).
- ``argparse``: any reference to ``argparse`` or an ``add_argument``/``add_parser``/``add_subparsers`` call.
- ``await``: ``await``, ``async for`` or ``async with`` in the body.
"""

from __future__ import annotations

import ast

_SQL_METHODS = frozenset({"execute", "executemany", "executescript", "fetchone", "fetchmany", "fetchall"})
_SQL_MODULES = frozenset({"sqlite3"})
_HTTP_MODULES = frozenset({"requests", "httpx", "aiohttp", "urllib"})
_ARGPARSE_NAMES = frozenset({"argparse", "add_argument", "add_parser", "add_subparsers"})


def _body_nodes(node: ast.FunctionDef | ast.AsyncFunctionDef) -> list[ast.AST]:
    """Every node of the body, excluding the docstring statement."""
    body = list(node.body)
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) and isinstance(body[0].value.value, str):
        body = body[1:]
    return [n for statement in body for n in ast.walk(statement)]


def python_effects(node: ast.FunctionDef | ast.AsyncFunctionDef) -> frozenset[str]:
    """The effect atoms (see module docstring) present in one function."""
    nodes = _body_nodes(node)
    atoms: set[str] = set()
    for item in nodes:
        if isinstance(item, (ast.Await, ast.AsyncFor, ast.AsyncWith)):
            atoms.add("await")
        elif isinstance(item, ast.Attribute):
            if item.attr in _SQL_METHODS:
                atoms.add("sql")
            if item.attr in _ARGPARSE_NAMES:
                atoms.add("argparse")
        elif isinstance(item, ast.Name):
            if item.id in _SQL_MODULES:
                atoms.add("sql")
            if item.id in _HTTP_MODULES:
                atoms.add("http")
            if item.id in _ARGPARSE_NAMES:
                atoms.add("argparse")
    return frozenset(atoms)
