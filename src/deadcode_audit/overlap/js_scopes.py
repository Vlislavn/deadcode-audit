"""Lexical scopes, binding resolution and the identifier-blind runtime token stream of a JS/TS function."""

from __future__ import annotations

from dataclasses import dataclass, field

from deadcode_audit.overlap.js_parser import node_key, source_text

FUNCTION_TYPES = frozenset(
    {
        "function_declaration",
        "generator_function_declaration",
        "function_expression",
        "generator_function",
        "arrow_function",
        "method_definition",
    }
)


_DECLARATION_FUNCTION_TYPES = frozenset(
    {"function_declaration", "generator_function_declaration"}
)


TRANSPARENT_EXPRESSION_TYPES = frozenset(
    {
        "parenthesized_expression",
        "as_expression",
        "satisfies_expression",
        "non_null_expression",
        "type_assertion",
        "instantiation_expression",
    }
)


_TYPE_ONLY_TYPES = frozenset(
    {
        "type_annotation",
        "return_type",
        "type_parameters",
        "type_arguments",
        "type_predicate",
        "implements_clause",
        "type_alias_declaration",
        "interface_declaration",
        "ambient_declaration",
    }
)


_PARAMETER_WRAPPER_TYPES = frozenset(
    {"required_parameter", "optional_parameter", "parameter"}
)


_PATTERN_TYPES = frozenset(
    {
        "identifier",
        "shorthand_property_identifier_pattern",
        "object_pattern",
        "array_pattern",
        "pair_pattern",
        "assignment_pattern",
        "object_assignment_pattern",
        "rest_pattern",
        "required_parameter",
        "optional_parameter",
        "parameter",
    }
)


_LEXICAL_SCOPE_TYPES = frozenset(
    {
        "statement_block",
        "catch_clause",
        "for_statement",
        "for_in_statement",
        "switch_body",
        "class_body",
    }
)


_LITERAL_TYPES = {
    "number": "<number>",
    "string": "<string>",
    "string_fragment": "<string>",
    "regex": "<regex>",
    "true": "<boolean>",
    "false": "<boolean>",
    "null": "<null>",
    "jsx_text": "<jsx-text>",
}


@dataclass
class _Scope:
    kind: str
    parent: _Scope | None
    candidates: list[tuple[int, str, tuple[int, int, str]]] = field(
        default_factory=list
    )
    bindings: dict[str, str] = field(default_factory=dict)

    @property
    def var_scope(self) -> _Scope:
        scope = self
        while scope.kind not in {"function", "static"} and scope.parent is not None:
            scope = scope.parent
        return scope


_VALUE_FIELD = {"pair_pattern": "value", "assignment_pattern": "left", "object_assignment_pattern": "left"}


def _pattern_identifiers(node):
    """Yield binding identifiers, not property keys or computed-key expressions."""
    if node.type in {"identifier", "shorthand_property_identifier_pattern"}:
        yield node
        return
    field = _VALUE_FIELD.get(node.type)
    if field is not None:
        target = node.child_by_field_name(field)
        if target is not None:
            yield from _pattern_identifiers(target)
            return
        if node.type != "object_assignment_pattern":
            return
    elif node.type not in _PATTERN_TYPES:
        return
    for child in node.named_children:
        if child.type in _PATTERN_TYPES:
            yield from _pattern_identifiers(child)


def _wrapped_pattern(wrapper):
    pattern = wrapper.child_by_field_name("pattern")
    if pattern is not None:
        return pattern
    return next((item for item in wrapper.named_children if item.type in _PATTERN_TYPES), None)


def _parameter_patterns(function_node):
    parameters = function_node.child_by_field_name("parameters")
    for child in parameters.named_children if parameters is not None else ():
        if child.type in _PARAMETER_WRAPPER_TYPES:
            pattern = _wrapped_pattern(child)
            if pattern is not None:
                yield pattern
        elif child.type in _PATTERN_TYPES:
            yield child
    parameter = function_node.child_by_field_name("parameter")
    if parameter is not None and parameter.type in _PATTERN_TYPES:
        yield parameter


def _pattern_names(pattern, buffer: bytes) -> list[str]:
    return [source_text(buffer, node) for node in _pattern_identifiers(pattern)]


def binding_label(pattern, buffer: bytes) -> str | None:
    names = _pattern_names(pattern, buffer)
    return ",".join(names) if names else None


def _assign_scopes(function_node):
    """Open a scope per function, static block and lexical block; return them and the node -> scope maps."""
    root_scope = _Scope("function", None)
    scopes = [root_scope]
    scope_for_node: dict[tuple[int, int, str], _Scope] = {}
    function_scopes: dict[tuple[int, int, str], _Scope] = {node_key(function_node): root_scope}

    def visit(node, scope: _Scope, is_root: bool = False):
        if not is_root and node.type in FUNCTION_TYPES:
            scope = _Scope("function", scope)
            function_scopes[node_key(node)] = scope
            scopes.append(scope)
        elif not is_root and node.type == "class_static_block":
            scope = _Scope("static", scope)
            scopes.append(scope)
        elif not is_root and node.type in _LEXICAL_SCOPE_TYPES:
            scope = _Scope("block", scope)
            scopes.append(scope)
        scope_for_node[node_key(node)] = scope
        for child in node.children:
            visit(child, scope)

    visit(function_node, root_scope, is_root=True)
    return scopes, scope_for_node, function_scopes


def _function_targets(node, function_node, function_scopes):
    function_scope = function_scopes[node_key(node)]
    targets = []
    name_node = node.child_by_field_name("name")
    if name_node is not None and node.type in (_DECLARATION_FUNCTION_TYPES | {"function_expression", "generator_function"}):
        declared_outside = node is not function_node and node.type in _DECLARATION_FUNCTION_TYPES
        targets.append(([name_node], function_scope.parent or function_scope if declared_outside else function_scope))
    parameters = [identifier for pattern in _parameter_patterns(node) for identifier in _pattern_identifiers(pattern)]
    targets.append((parameters, function_scope))
    return targets


def _class_targets(node, node_scope, scope_for_node):
    name_node = node.child_by_field_name("name")
    if name_node is None:
        return []
    body = node.child_by_field_name("body")
    scope = scope_for_node[node_key(body)] if node.type == "class" and body is not None else node_scope
    return [([name_node], scope)]


def _declarator_targets(node, node_scope):
    pattern = node.child_by_field_name("name")
    if pattern is None:
        return []
    declaration = node.parent
    is_var = declaration is not None and declaration.type == "variable_declaration"
    return [(list(_pattern_identifiers(pattern)), node_scope.var_scope if is_var else node_scope)]


def _binding_targets(node, node_scope, function_node, scope_for_node, function_scopes):
    """``(identifiers, scope)`` pairs the node declares: functions, parameters, classes, catch and variables."""
    if node.type in FUNCTION_TYPES:
        return _function_targets(node, function_node, function_scopes)
    if node.type in {"class_declaration", "class"}:
        return _class_targets(node, node_scope, scope_for_node)
    if node.type == "catch_clause":
        parameter = node.child_by_field_name("parameter")
        return [(list(_pattern_identifiers(parameter)), node_scope)] if parameter is not None else []
    if node.type == "variable_declarator":
        return _declarator_targets(node, node_scope)
    return []


def _build_scopes(function_node, buffer: bytes):
    scopes, scope_for_node, function_scopes = _assign_scopes(function_node)
    pending = [function_node]
    while pending:
        node = pending.pop()
        node_scope = scope_for_node[node_key(node)]
        for identifiers, scope in _binding_targets(node, node_scope, function_node, scope_for_node, function_scopes):
            for identifier in identifiers:
                scope.candidates.append((identifier.start_byte, source_text(buffer, identifier), node_key(identifier)))
                scope_for_node[node_key(identifier)] = scope
        pending.extend(reversed(node.children))

    next_placeholder = 0
    for scope in scopes:
        for _, name, _ in sorted(scope.candidates):
            if name not in scope.bindings:
                scope.bindings[name] = f"V{next_placeholder}"
                next_placeholder += 1

    return scope_for_node


def _resolve_local(
    node, scope_for_node: dict[tuple[int, int, str], _Scope]
) -> str | None:
    scope = scope_for_node.get(node_key(node))
    name = node.text.decode("utf-8")
    while scope is not None:
        if name in scope.bindings:
            return scope.bindings[name]
        scope = scope.parent
    return None


def _literal_token(node, buffer: bytes) -> str:
    literal = node
    if (
        node.type == "string_fragment"
        and node.parent is not None
        and node.parent.type == "string"
    ):
        literal = node.parent
    parent = literal.parent
    is_member_key = parent is not None and (
        (
            parent.type == "subscript_expression"
            and parent.child_by_field_name("index") == literal
        )
        or (parent.type == "pair" and parent.child_by_field_name("key") == literal)
        or (
            parent.type == "method_definition"
            and parent.child_by_field_name("name") == literal
        )
    )
    if is_member_key:
        return f".{source_text(buffer, literal)}"
    return _LITERAL_TYPES[node.type]


def _leaf_tokens(node, buffer: bytes, scope_for_node) -> list[str]:
    """Tokens of a childless node: locals become placeholders, free names keep their text."""
    name = source_text(buffer, node)
    if node.type == "identifier":
        local = _resolve_local(node, scope_for_node)
        return [local if local is not None else f"#{name}"]
    if node.type in {"property_identifier", "private_property_identifier"}:
        return [f".{name}"]
    if node.type in {"shorthand_property_identifier_pattern", "shorthand_property_identifier"}:
        return [f".{name}", _resolve_local(node, scope_for_node) or f"#{name}"]
    if node.type in _LITERAL_TYPES:
        return [_literal_token(node, buffer)]
    if node.type == "jsx_identifier":
        return [f"#jsx:{name}"]
    return ["#undefined" if node.type == "undefined" else node.type]


def _mode_tokens(function_node) -> list[str]:
    tokens = []
    if any(child.type == "async" for child in function_node.children):
        tokens.append("MODE:async")
    generator_type = function_node.type in {"generator_function", "generator_function_declaration"}
    if generator_type or any(child.type == "*" for child in function_node.children):
        tokens.append("MODE:generator")
    return tokens


def runtime_body_tokens(function_node, buffer: bytes, sizes: dict | None = None) -> tuple[str, ...]:
    body = function_node.child_by_field_name("body")
    if body is None:
        return ()
    scope_for_node = _build_scopes(function_node, buffer)
    tokens: list[str] = []

    def emit(node) -> None:
        if node.type == "comment" or node.type.endswith("_comment") or node.type in _TYPE_ONLY_TYPES:
            return
        if node.type in TRANSPARENT_EXPRESSION_TYPES:
            named = [child for child in node.named_children if child.type not in _TYPE_ONLY_TYPES]
            if named:
                emit(named[0] if node.type != "type_assertion" else named[-1])
            return
        if node.type in _PARAMETER_WRAPPER_TYPES:
            for child in node.children:
                if child.type not in _TYPE_ONLY_TYPES:
                    emit(child)
            return
        start = len(tokens)
        tokens.append(f"({node.type}")
        if node.child_count == 0:
            tokens.extend(_leaf_tokens(node, buffer, scope_for_node))
        else:
            for child in node.children:
                emit(child)
        tokens.append(")")
        if sizes is not None:
            sizes[node_key(node)] = len(tokens) - start

    tokens.extend(_mode_tokens(function_node))
    emit(body)
    return tuple(tokens)
