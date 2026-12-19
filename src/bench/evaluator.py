"""Finite Python AST interpreter. Standard library only; source remains inert data."""

import ast
from typing import cast

from bench.evaluator_ops import binary, builtin, comparison, string_method
from bench.evaluator_syntax import BUILTINS, TYPE_NAMES, Program, literal, parse_program
from bench.evaluator_values import (
    ControlledRaise,
    EvaluationObservation,
    EvalValue,
    TypeTag,
    Unsupported,
    Value,
    bounded,
    value_tag,
)


class Returned(Exception):
    def __init__(self, value: Value) -> None:
        self.value = value


class Interpreter:
    def __init__(self, program: Program, step_limit: int = 20000) -> None:
        self.program = program
        self.step_limit = step_limit
        self.steps = 0

    def _step(self) -> None:
        self.steps += 1
        if self.steps > self.step_limit:
            raise Unsupported("STEP_BUDGET_EXHAUSTED")

    def invoke(self, name: str, args: list[Value], kwargs: dict[str, Value]) -> Value:
        function = self.program.functions.get(name)
        if function is None:
            raise Unsupported("UNDECLARED_FUNCTION")
        local = _bind(function, args, kwargs)
        try:
            self._block(function.body, local)
        except Returned as returned:
            return bounded(returned.value)
        return None

    def _block(self, statements: list[ast.stmt], local: dict[str, EvalValue]) -> None:
        for node in statements:
            self._step()
            self._statement(node, local)

    def _statement(self, node: ast.stmt, local: dict[str, EvalValue]) -> None:
        if isinstance(node, ast.Return):
            result = self.expression(node.value, local) if node.value is not None else None
            raise Returned(bounded(result))
        if isinstance(node, ast.Assign):
            value = bounded(self.expression(node.value, local))
            self._assign(node.targets[0], value, local)
            if len(local) > 32:
                raise Unsupported("LOCAL_COUNT_BOUND")
            return
        if isinstance(node, ast.If):
            selected = node.body if _truth(self.expression(node.test, local)) else node.orelse
            self._block(selected, local)
            return
        if isinstance(node, ast.Raise):
            _raise(node)
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            return
        raise Unsupported("STATEMENT_UNSUPPORTED")

    def _assign(self, target: ast.expr, value: Value, local: dict[str, EvalValue]) -> None:
        if isinstance(target, ast.Name):
            local[target.id] = value
            return
        if isinstance(target, (ast.Tuple, ast.List)) and isinstance(
            value, (list, tuple, str, dict)
        ):
            if len(target.elts) != len(value):
                raise ControlledRaise("ValueError")
            for child, item in zip(target.elts, value, strict=True):
                self._assign(child, item, local)
            return
        raise ControlledRaise("TypeError")

    def expression(self, node: ast.expr, local: dict[str, EvalValue]) -> EvalValue:
        self._step()
        dispatch = {
            ast.Constant: self._constant,
            ast.Name: self._name,
            ast.List: self._sequence,
            ast.Tuple: self._sequence,
            ast.Dict: self._dictionary,
            ast.BinOp: self._binary,
            ast.UnaryOp: self._unary,
            ast.BoolOp: self._boolean,
            ast.Compare: self._compare,
            ast.IfExp: self._conditional,
            ast.Subscript: self._subscript,
            ast.Call: self._call,
        }
        operation = dispatch.get(type(node))
        if operation is None:
            raise Unsupported("EXPRESSION_UNSUPPORTED")
        return operation(node, local)

    def _constant(self, node: ast.expr, _local: dict[str, EvalValue]) -> EvalValue:
        assert isinstance(node, ast.Constant)
        return bounded(node.value)

    def _name(self, node: ast.expr, local: dict[str, EvalValue]) -> EvalValue:
        assert isinstance(node, ast.Name)
        if node.id in local:
            return local[node.id]
        if node.id in self.program.constants:
            return self.program.constants[node.id]
        if node.id in TYPE_NAMES:
            return TypeTag(node.id.lower() if node.id != "None" else "null")
        raise Unsupported("NAME_UNBOUND")

    def _sequence(self, node: ast.expr, local: dict[str, EvalValue]) -> EvalValue:
        assert isinstance(node, (ast.List, ast.Tuple))
        if len(node.elts) > 128:
            raise Unsupported("SEQUENCE_ALLOCATION_BOUND")
        items = [bounded(self.expression(child, local)) for child in node.elts]
        return bounded(tuple(items) if isinstance(node, ast.Tuple) else items)

    def _dictionary(self, node: ast.expr, local: dict[str, EvalValue]) -> EvalValue:
        assert isinstance(node, ast.Dict)
        if len(node.keys) > 64:
            raise Unsupported("DICT_ALLOCATION_BOUND")
        result: dict[str, Value] = {}
        for key, value in zip(node.keys, node.values, strict=True):
            if key is None:
                raise Unsupported("DICT_EXPANSION_UNSUPPORTED")
            name = self.expression(key, local)
            if type(name) is not str or name in result:
                raise Unsupported("DICT_KEY_UNSUPPORTED")
            assert isinstance(name, str)
            result[name] = bounded(self.expression(value, local))
        return bounded(result)

    def _binary(self, node: ast.expr, local: dict[str, EvalValue]) -> EvalValue:
        assert isinstance(node, ast.BinOp)
        return binary(
            node.op,
            bounded(self.expression(node.left, local)),
            bounded(self.expression(node.right, local)),
        )

    def _unary(self, node: ast.expr, local: dict[str, EvalValue]) -> EvalValue:
        assert isinstance(node, ast.UnaryOp)
        value = bounded(self.expression(node.operand, local))
        if isinstance(node.op, ast.Not):
            return not value
        if not isinstance(value, (int, float)):
            raise ControlledRaise("TypeError")
        return bounded(-value if isinstance(node.op, ast.USub) else +value)

    def _boolean(self, node: ast.expr, local: dict[str, EvalValue]) -> EvalValue:
        assert isinstance(node, ast.BoolOp)
        value: EvalValue = None
        for child in node.values:
            value = self.expression(child, local)
            truth = _truth(value)
            if isinstance(node.op, ast.And) and not truth:
                return value
            if isinstance(node.op, ast.Or) and truth:
                return value
        return value

    def _compare(self, node: ast.expr, local: dict[str, EvalValue]) -> EvalValue:
        assert isinstance(node, ast.Compare)
        left = self.expression(node.left, local)
        for operation, child in zip(node.ops, node.comparators, strict=True):
            right = self.expression(child, local)
            if not comparison(operation, left, right):
                return False
            left = right
        return True

    def _conditional(self, node: ast.expr, local: dict[str, EvalValue]) -> EvalValue:
        assert isinstance(node, ast.IfExp)
        selected = node.body if _truth(self.expression(node.test, local)) else node.orelse
        return self.expression(selected, local)

    def _subscript(self, node: ast.expr, local: dict[str, EvalValue]) -> EvalValue:
        assert isinstance(node, ast.Subscript)
        value = bounded(self.expression(node.value, local))
        if isinstance(node.slice, ast.Slice):
            if not isinstance(value, (str, list, tuple)):
                raise ControlledRaise("TypeError")
            return bounded(value[self._slice(node.slice, local)])
        index = bounded(self.expression(node.slice, local))
        return _index(value, index)

    def _slice(self, node: ast.Slice, local: dict[str, EvalValue]) -> slice:
        indexes = []
        for child in (node.lower, node.upper, node.step):
            value = bounded(self.expression(child, local)) if child is not None else None
            if value is not None and type(value) not in {int, bool}:
                raise ControlledRaise("TypeError")
            indexes.append(cast(int | None, value))
        return slice(*indexes)

    def _call(self, node: ast.expr, local: dict[str, EvalValue]) -> EvalValue:
        assert isinstance(node, ast.Call)
        if isinstance(node.func, ast.Name) and node.func.id == "isinstance":
            return self._isinstance(node, local)
        args = [self.expression(child, local) for child in node.args]
        kwargs = {
            keyword.arg: bounded(self.expression(keyword.value, local))
            for keyword in node.keywords
            if keyword.arg is not None
        }
        return self._dispatch_call(node, args, kwargs, local)

    def _isinstance(self, node: ast.Call, local: dict[str, EvalValue]) -> EvalValue:
        if len(node.args) != 2 or node.keywords:
            raise ControlledRaise("TypeError")
        value = bounded(self.expression(node.args[0], local))
        tag_node = node.args[1]
        nodes = tag_node.elts if isinstance(tag_node, ast.Tuple) else [tag_node]
        tags = [self.expression(child, local) for child in nodes]
        if any(not isinstance(tag, TypeTag) for tag in tags):
            raise ControlledRaise("TypeError")
        tag = value_tag(value)
        return tag in tags or (tag == TypeTag.BOOL and TypeTag.INT in tags)

    def _dispatch_call(
        self,
        node: ast.Call,
        args: list[EvalValue],
        kwargs: dict[str, Value],
        local: dict[str, EvalValue],
    ) -> EvalValue:
        if isinstance(node.func, ast.Attribute):
            if kwargs:
                raise Unsupported("METHOD_KEYWORDS_UNSUPPORTED")
            value = bounded(self.expression(node.func.value, local))
            return string_method(node.func.attr, value, [bounded(arg) for arg in args])
        assert isinstance(node.func, ast.Name)
        if node.func.id in BUILTINS:
            if kwargs:
                raise Unsupported("BUILTIN_KEYWORDS_UNSUPPORTED")
            return builtin(node.func.id, args)
        return self.invoke(node.func.id, [bounded(arg) for arg in args], kwargs)


def _bind(
    function: ast.FunctionDef, args: list[Value], kwargs: dict[str, Value]
) -> dict[str, EvalValue]:
    names = [item.arg for item in function.args.args]
    keyword_names = [item.arg for item in function.args.kwonlyargs]
    if len(args) > len(names) or len(args) + len(kwargs) > 8:
        raise ControlledRaise("TypeError")
    result: dict[str, EvalValue] = {
        name: bounded(value) for name, value in zip(names[: len(args)], args, strict=True)
    }
    _bind_keywords(result, kwargs, names + keyword_names)
    _bind_defaults(result, names + keyword_names, _defaults(function))
    return result


def _defaults(function: ast.FunctionDef) -> dict[str, Value]:
    names = [item.arg for item in function.args.args]
    result = {
        name: literal(default)
        for name, default in zip(
            names[len(names) - len(function.args.defaults) :], function.args.defaults, strict=True
        )
    }
    for parameter, default in zip(function.args.kwonlyargs, function.args.kw_defaults, strict=True):
        if default is not None:
            result[parameter.arg] = literal(default)
    return result


def _index(value: Value, index: Value) -> Value:
    if isinstance(value, dict) and isinstance(index, str):
        return bounded(value[index])
    if isinstance(value, (str, list, tuple)) and type(index) in {int, bool}:
        return bounded(value[cast(int, index)])
    raise ControlledRaise("TypeError")


def _raise(node: ast.Raise) -> None:
    exception = node.exc
    if isinstance(exception, ast.Call) and isinstance(exception.func, ast.Name):
        raise ControlledRaise(exception.func.id)
    if isinstance(exception, ast.Name):
        raise ControlledRaise(exception.id)
    raise Unsupported("RAISE_UNSUPPORTED")


def evaluate_source(
    source: str,
    declared_functions: tuple[str, ...],
    function: str,
    args: list[Value],
    kwargs: dict[str, Value],
    *,
    step_limit: int = 20000,
) -> EvaluationObservation:
    interpreter: Interpreter | None = None
    try:
        program = parse_program(source, declared_functions)
        interpreter = Interpreter(program, min(step_limit, 20000))
        result = interpreter.invoke(function, args, kwargs)
        return EvaluationObservation("return", value=result, steps=interpreter.steps)
    except ControlledRaise as exc:
        return EvaluationObservation("raises", exception=exc.tag, steps=_steps(interpreter))
    except UnicodeError:
        return EvaluationObservation(
            "unsupported", reason="VALUE_UTF8_INVALID", steps=_steps(interpreter)
        )
    except (ValueError, TypeError, ZeroDivisionError) as exc:
        return EvaluationObservation(
            "raises", exception=type(exc).__name__, steps=_steps(interpreter)
        )
    except Unsupported as exc:
        return EvaluationObservation("unsupported", reason=exc.reason, steps=_steps(interpreter))
    except (IndexError, KeyError, OverflowError, RecursionError) as exc:
        return EvaluationObservation(
            "unsupported", reason=f"PRIMITIVE_{type(exc).__name__}", steps=_steps(interpreter)
        )


def _steps(interpreter: Interpreter | None) -> int:
    return interpreter.steps if interpreter is not None else 0


def _truth(value: EvalValue) -> bool:
    if isinstance(value, TypeTag):
        raise Unsupported("TYPE_TAG_TRUTH_UNSUPPORTED")
    return bool(value)


def _bind_keywords(
    result: dict[str, EvalValue], kwargs: dict[str, Value], names: list[str]
) -> None:
    for name, value in kwargs.items():
        if name in result or name not in names:
            raise ControlledRaise("TypeError")
        result[name] = bounded(value)


def _bind_defaults(
    result: dict[str, EvalValue], names: list[str], defaults: dict[str, Value]
) -> None:
    for name in names:
        if name in result:
            continue
        if name not in defaults:
            raise ControlledRaise("TypeError")
        result[name] = defaults[name]
