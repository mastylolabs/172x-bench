"""Explicit finite AST admission. Target bytecode and annotations are never evaluated."""

import ast
import re
from dataclasses import dataclass

from bench.evaluator_values import Unsupported, Value, bounded

BUILTINS = frozenset({"len", "abs", "min", "max", "int", "str", "bool", "type", "isinstance"})
TYPE_NAMES = frozenset({"int", "float", "str", "bool", "list", "tuple", "dict", "None"})
EXCEPTIONS = frozenset({"ValueError", "TypeError", "ZeroDivisionError"})
METHODS = frozenset(
    {
        "strip",
        "lstrip",
        "rstrip",
        "lower",
        "upper",
        "split",
        "rsplit",
        "startswith",
        "endswith",
        "isdigit",
        "join",
        "replace",
    }
)
RESERVED = BUILTINS | TYPE_NAMES | EXCEPTIONS
ALLOWED_NODES = frozenset(
    {
        ast.Module,
        ast.FunctionDef,
        ast.arguments,
        ast.arg,
        ast.Expr,
        ast.Return,
        ast.Assign,
        ast.If,
        ast.Raise,
        ast.Constant,
        ast.List,
        ast.Tuple,
        ast.Dict,
        ast.Name,
        ast.Load,
        ast.Store,
        ast.BinOp,
        ast.Add,
        ast.Sub,
        ast.Mult,
        ast.Div,
        ast.FloorDiv,
        ast.Mod,
        ast.UnaryOp,
        ast.UAdd,
        ast.USub,
        ast.Not,
        ast.BoolOp,
        ast.And,
        ast.Or,
        ast.Compare,
        ast.Eq,
        ast.NotEq,
        ast.Lt,
        ast.LtE,
        ast.Gt,
        ast.GtE,
        ast.Is,
        ast.IsNot,
        ast.In,
        ast.NotIn,
        ast.IfExp,
        ast.Subscript,
        ast.Slice,
        ast.Call,
        ast.keyword,
        ast.Attribute,
        ast.BitOr,
    }
)


@dataclass(frozen=True, slots=True)
class Program:
    functions: dict[str, ast.FunctionDef]
    constants: dict[str, Value]


def parse_program(source: str, declared_functions: tuple[str, ...]) -> Program:
    if len(source.encode("utf-8")) > 65536:
        raise Unsupported("MODULE_BYTE_BOUND")
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError) as exc:
        raise Unsupported("SOURCE_SYNTAX_UNSUPPORTED") from exc
    _tree_bounds(tree)
    functions, constants = _module(tree, declared_functions)
    for function in functions.values():
        _function(function, frozenset(functions))
    _call_graph(functions)
    return Program(functions, constants)


def _tree_bounds(tree: ast.AST) -> None:
    pending = [(tree, 0)]
    count = 0
    while pending:
        node, depth = pending.pop()
        count += 1
        if count > 4096 or depth > 32:
            raise Unsupported("AST_BOUND")
        if type(node) not in ALLOWED_NODES:
            raise Unsupported(f"NODE_UNSUPPORTED_{type(node).__name__}")
        pending.extend((child, depth + 1) for child in ast.iter_child_nodes(node))


def _module(
    tree: ast.Module, declared: tuple[str, ...]
) -> tuple[dict[str, ast.FunctionDef], dict[str, Value]]:
    if not 1 <= len(declared) <= 4 or len(set(declared)) != len(declared):
        raise Unsupported("FUNCTION_DECLARATION_BOUND")
    functions: dict[str, ast.FunctionDef] = {}
    constants: dict[str, Value] = {}
    for node in tree.body:
        _module_node(node, declared, functions, constants)
    if set(functions) != set(declared):
        raise Unsupported("DECLARED_FUNCTION_MISSING")
    return functions, constants


def literal(node: ast.expr) -> Value:
    if isinstance(node, ast.Constant):
        return bounded(node.value)
    if isinstance(node, (ast.List, ast.Tuple)):
        if len(node.elts) > 128:
            raise Unsupported("SEQUENCE_ALLOCATION_BOUND")
        items = [literal(item) for item in node.elts]
        return bounded(tuple(items) if isinstance(node, ast.Tuple) else items)
    if isinstance(node, ast.Dict):
        return _literal_dict(node)
    return _signed_literal(node)


def _literal_dict(node: ast.Dict) -> Value:
    if len(node.keys) > 64:
        raise Unsupported("DICT_ALLOCATION_BOUND")
    result: dict[str, Value] = {}
    for key, item in zip(node.keys, node.values, strict=True):
        if key is None:
            raise Unsupported("DICT_EXPANSION_UNSUPPORTED")
        name = literal(key)
        if type(name) is not str or name in result:
            raise Unsupported("DICT_KEY_UNSUPPORTED")
        assert isinstance(name, str)
        result[name] = literal(item)
    return bounded(result)


def _identifier(name: str) -> None:
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", name) or "__" in name:
        raise Unsupported("IDENTIFIER_UNSUPPORTED")


def _constant_assignment(
    node: ast.Assign, constants: dict[str, Value], functions: frozenset[str]
) -> None:
    if len(node.targets) != 1 or not isinstance(node.targets[0], ast.Name):
        raise Unsupported("CONSTANT_ASSIGNMENT_UNSUPPORTED")
    name = node.targets[0].id
    _binding(name, functions)
    if name in constants:
        raise Unsupported("CONSTANT_REBINDING_UNSUPPORTED")
    constants[name] = literal(node.value)


def _function(node: ast.FunctionDef, functions: frozenset[str]) -> None:
    _function_form(node)
    for parameter in [*node.args.args, *node.args.kwonlyargs]:
        _binding(parameter.arg, functions)
        if parameter.annotation is not None:
            _annotation(parameter.annotation)
    for default in [*node.args.defaults, *node.args.kw_defaults]:
        if default is not None:
            literal(default)
    if node.returns is not None:
        _annotation(node.returns)
    for statement in node.body:
        _statement(statement, functions)


def _binding(name: str, functions: frozenset[str]) -> None:
    _identifier(name)
    if name in functions | RESERVED:
        raise Unsupported("RESERVED_BINDING")


def _annotation(node: ast.expr) -> None:
    if isinstance(node, ast.Name) and node.id in TYPE_NAMES:
        return
    if isinstance(node, ast.Constant) and node.value is None:
        return
    if isinstance(node, (ast.Tuple, ast.List)):
        for item in node.elts:
            _annotation(item)
        return
    _compound_annotation(node)


def _docstring(node: ast.stmt) -> bool:
    return (
        isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    )


def _statement(node: ast.stmt, functions: frozenset[str]) -> None:
    if _docstring(node):
        return
    if isinstance(node, ast.Return):
        if node.value is not None:
            _expression(node.value, functions)
        return
    if isinstance(node, ast.Assign):
        _assignment(node, functions)
        return
    if isinstance(node, ast.If):
        _expression(node.test, functions)
        for child in [*node.body, *node.orelse]:
            _statement(child, functions)
        return
    if isinstance(node, ast.Raise):
        _raise(node)
        return
    raise Unsupported("STATEMENT_UNSUPPORTED")


def _assignment(node: ast.Assign, functions: frozenset[str]) -> None:
    if len(node.targets) != 1:
        raise Unsupported("ASSIGNMENT_FORM_UNSUPPORTED")
    _target(node.targets[0], functions)
    _expression(node.value, functions)


def _target(node: ast.expr, functions: frozenset[str]) -> None:
    if isinstance(node, ast.Name):
        _binding(node.id, functions)
        return
    if isinstance(node, (ast.Tuple, ast.List)):
        for child in node.elts:
            _target(child, functions)
        return
    raise Unsupported("ASSIGNMENT_TARGET_UNSUPPORTED")


def _raise(node: ast.Raise) -> None:
    if node.cause is not None or node.exc is None:
        raise Unsupported("RAISE_UNSUPPORTED")
    exception = node.exc
    if isinstance(exception, ast.Name) and exception.id in EXCEPTIONS:
        return
    _exception_call(exception)


def _expression(node: ast.expr, functions: frozenset[str]) -> None:
    for child in ast.walk(node):
        _expression_node(child, functions)


def _call(node: ast.Call, functions: frozenset[str]) -> None:
    if any(keyword.arg is None for keyword in node.keywords):
        raise Unsupported("CALL_EXPANSION_UNSUPPORTED")
    if isinstance(node.func, ast.Name) and node.func.id in functions | BUILTINS:
        return
    if isinstance(node.func, ast.Attribute) and node.func.attr in METHODS:
        return
    raise Unsupported("CALL_UNSUPPORTED")


def _call_graph(functions: dict[str, ast.FunctionDef]) -> None:
    graph = {
        name: {
            node.func.id
            for node in ast.walk(function)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in functions
        }
        for name, function in functions.items()
    }
    for name in graph:
        _graph_depth(name, graph, ())


def _graph_depth(name: str, graph: dict[str, set[str]], path: tuple[str, ...]) -> None:
    if name in path or len(path) >= 4:
        raise Unsupported("CALL_GRAPH_BOUND")
    for child in graph[name]:
        _graph_depth(child, graph, (*path, name))


def _module_node(
    node: ast.stmt,
    declared: tuple[str, ...],
    functions: dict[str, ast.FunctionDef],
    constants: dict[str, Value],
) -> None:
    if isinstance(node, ast.FunctionDef):
        _identifier(node.name)
        if node.name not in declared or node.name in functions or node.name in RESERVED:
            raise Unsupported("UNDECLARED_OR_DUPLICATE_FUNCTION")
        functions[node.name] = node
    elif _docstring(node):
        return
    elif isinstance(node, ast.Assign):
        _constant_assignment(node, constants, frozenset(declared))
    else:
        raise Unsupported("MODULE_STATEMENT_UNSUPPORTED")


def _signed_literal(node: ast.expr) -> Value:
    if not isinstance(node, ast.UnaryOp) or not isinstance(node.op, (ast.UAdd, ast.USub)):
        raise Unsupported("LITERAL_UNSUPPORTED")
    value = literal(node.operand)
    if type(value) not in {int, float}:
        raise Unsupported("LITERAL_UNSUPPORTED")
    assert isinstance(value, (int, float))
    return bounded(-value if isinstance(node.op, ast.USub) else value)


def _function_form(node: ast.FunctionDef) -> None:
    if node.decorator_list or node.type_params or node.args.vararg or node.args.kwarg:
        raise Unsupported("FUNCTION_FORM_UNSUPPORTED")
    if node.args.posonlyargs or len(node.args.args) + len(node.args.kwonlyargs) > 8:
        raise Unsupported("PARAMETER_FORM_UNSUPPORTED")


def _compound_annotation(node: ast.expr) -> None:
    if (
        isinstance(node, ast.Subscript)
        and isinstance(node.value, ast.Name)
        and node.value.id in {"list", "tuple", "dict"}
    ):
        _annotation(node.slice)
        return
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        _annotation(node.left)
        _annotation(node.right)
        return
    raise Unsupported("ANNOTATION_UNSUPPORTED")


def _exception_call(exception: ast.expr) -> None:
    if not isinstance(exception, ast.Call) or not isinstance(exception.func, ast.Name):
        raise Unsupported("RAISE_UNSUPPORTED")
    if exception.func.id not in EXCEPTIONS or exception.keywords or len(exception.args) > 1:
        raise Unsupported("RAISE_UNSUPPORTED")
    if exception.args and type(literal(exception.args[0])) is not str:
        raise Unsupported("EXCEPTION_MESSAGE_UNSUPPORTED")


def _expression_node(child: ast.AST, functions: frozenset[str]) -> None:
    if isinstance(child, ast.Name):
        _identifier(child.id)
    if isinstance(child, ast.Call):
        _call(child, functions)
    if isinstance(child, ast.Attribute) and child.attr not in METHODS:
        raise Unsupported("ATTRIBUTE_UNSUPPORTED")
    if isinstance(child, ast.BinOp) and isinstance(child.op, ast.BitOr):
        raise Unsupported("OPERATOR_UNSUPPORTED")
    if isinstance(child, ast.Dict) and any(key is None for key in child.keys):
        raise Unsupported("DICT_EXPANSION_UNSUPPORTED")
