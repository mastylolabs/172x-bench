"""Fixed primitive operations with amplification guards before allocation."""

import ast
import operator
from collections.abc import Callable, Iterable, Sequence
from typing import cast

from bench.evaluator_values import (
    ControlledRaise,
    EvalValue,
    TypeTag,
    Unsupported,
    Value,
    bounded,
    value_tag,
)

type Numeric = int | float
NUMERIC_OPS: dict[type[ast.operator], Callable[[Numeric, Numeric], Numeric]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
}
COMPARE_OPS: dict[type[ast.cmpop], Callable[[Value, Value], bool]] = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: cast(Callable[[Value, Value], bool], operator.lt),
    ast.LtE: cast(Callable[[Value, Value], bool], operator.le),
    ast.Gt: cast(Callable[[Value, Value], bool], operator.gt),
    ast.GtE: cast(Callable[[Value, Value], bool], operator.ge),
}


def binary(op: ast.operator, left: Value, right: Value) -> Value:
    if type(left) in {int, float, bool} and type(right) in {int, float, bool}:
        operation = NUMERIC_OPS.get(type(op))
        if operation is None:
            raise Unsupported("OPERATOR_UNSUPPORTED")
        return bounded(operation(cast(Numeric, left), cast(Numeric, right)))
    if isinstance(op, ast.Add) and type(left) is type(right):
        return _concatenate(left, right)
    if isinstance(op, ast.Mult):
        return _repeat(left, right)
    raise ControlledRaise("TypeError")


def _concatenate(left: Value, right: Value) -> Value:
    if type(left) is str and type(right) is str:
        assert isinstance(left, str) and isinstance(right, str)
        _string_length(len(left.encode("utf-8")) + len(right.encode("utf-8")))
        return bounded(left + right)
    return _sequence_concatenate(left, right)


def _repeat(left: Value, right: Value) -> Value:
    if type(left) is int or type(left) is bool:
        left, right = right, left
    if type(right) not in {int, bool} or not isinstance(left, (str, list, tuple)):
        raise ControlledRaise("TypeError")
    count = max(0, cast(int, right))
    if isinstance(left, str):
        _string_length(len(left.encode("utf-8")) * count)
    elif len(left) * count > 128:
        raise Unsupported("SEQUENCE_ALLOCATION_BOUND")
    return bounded(left * count)


def comparison(op: ast.cmpop, left: EvalValue, right: EvalValue) -> bool:
    if isinstance(op, (ast.Is, ast.IsNot)):
        return _identity(op, left, right)
    if isinstance(left, TypeTag) or isinstance(right, TypeTag):
        if not isinstance(op, (ast.Eq, ast.NotEq)):
            raise Unsupported("TYPE_TAG_COMPARISON_UNSUPPORTED")
        return (left == right) if isinstance(op, ast.Eq) else (left != right)
    if isinstance(op, (ast.In, ast.NotIn)):
        if not isinstance(right, (str, list, tuple, dict)):
            raise ControlledRaise("TypeError")
        result = operator.contains(right, left)
        return not result if isinstance(op, ast.NotIn) else result
    operation = COMPARE_OPS.get(type(op))
    if operation is None:
        raise Unsupported("COMPARISON_UNSUPPORTED")
    return operation(left, right)


def _identity(op: ast.cmpop, left: EvalValue, right: EvalValue) -> bool:
    if not _identity_allowed(left) or not _identity_allowed(right):
        raise Unsupported("IDENTITY_UNSUPPORTED")
    result = left is right
    return not result if isinstance(op, ast.IsNot) else result


def _identity_allowed(value: EvalValue) -> bool:
    return value is None or type(value) is bool or isinstance(value, TypeTag)


def builtin(name: str, args: list[EvalValue]) -> EvalValue:
    dispatch: dict[str, Callable[[list[EvalValue]], EvalValue]] = {
        "len": _length,
        "abs": _absolute,
        "min": _minimum,
        "max": _maximum,
        "int": _integer,
        "str": _string,
        "bool": _boolean,
        "type": _type,
    }
    operation = dispatch.get(name)
    if operation is None:
        raise Unsupported("BUILTIN_UNSUPPORTED")
    return operation(args)


def _one(args: Sequence[EvalValue]) -> Value:
    if any(isinstance(value, TypeTag) for value in args):
        raise Unsupported("TYPE_TAG_OPERAND_UNSUPPORTED")
    if len(args) != 1:
        raise ControlledRaise("TypeError")
    return cast(Value, args[0])


def _length(args: list[EvalValue]) -> Value:
    value = _one(args)
    if not isinstance(value, (str, list, tuple, dict)):
        raise ControlledRaise("TypeError")
    return len(value)


def _absolute(args: list[EvalValue]) -> Value:
    value = _one(args)
    if not isinstance(value, (int, float)):
        raise ControlledRaise("TypeError")
    return bounded(abs(value))


def _extreme(args: list[EvalValue], *, maximum: bool) -> Value:
    iterator = iter(_extreme_values(args))
    try:
        selected = bounded(next(iterator))
    except StopIteration as exc:
        raise ControlledRaise("ValueError") from exc
    for item in iterator:
        candidate = bounded(item)
        op = ast.Gt() if maximum else ast.Lt()
        if comparison(op, candidate, selected):
            selected = candidate
    return selected


def _extreme_values(args: list[EvalValue]) -> Iterable[EvalValue]:
    if any(isinstance(value, TypeTag) for value in args):
        raise Unsupported("TYPE_TAG_OPERAND_UNSUPPORTED")
    if not args:
        raise ControlledRaise("TypeError")
    if len(args) == 1:
        if not isinstance(args[0], (str, list, tuple, dict)):
            raise ControlledRaise("TypeError")
        return args[0]
    return args


def _minimum(args: list[EvalValue]) -> Value:
    return _extreme(args, maximum=False)


def _maximum(args: list[EvalValue]) -> Value:
    return _extreme(args, maximum=True)


def _integer(args: list[EvalValue]) -> Value:
    if not args:
        return 0
    value = _one(args)
    if isinstance(value, str) and len(value.strip().lstrip("+-")) > 20:
        raise Unsupported("INTEGER_ALLOCATION_BOUND")
    if not isinstance(value, (str, int, float)):
        raise ControlledRaise("TypeError")
    return bounded(int(value))


def _string(args: list[EvalValue]) -> Value:
    if not args:
        return ""
    value = _one(args)
    if isinstance(value, str):
        return value
    _representation_length(value)
    return bounded(str(value))


def _representation_length(value: Value) -> int:
    if isinstance(value, str):
        size = 2 + sum(len(repr(char).encode("utf-8")) - 2 for char in value)
        _string_length(size)
        return size
    if isinstance(value, dict):
        size = 2 + sum(
            _representation_length(key) + _representation_length(item) + 4
            for key, item in value.items()
        )
    elif isinstance(value, (list, tuple)):
        size = 2 + sum(_representation_length(item) + 2 for item in value)
    else:
        size = len(repr(value).encode("utf-8"))
    _string_length(size)
    return size


def _boolean(args: list[EvalValue]) -> Value:
    return bool(_one(args)) if args else False


def _type(args: list[EvalValue]) -> EvalValue:
    return value_tag(_one(args))


def _string_length(length: int) -> None:
    if length > 4096:
        raise Unsupported("STRING_ALLOCATION_BOUND")


def string_method(name: str, value: Value, args: list[Value]) -> Value:
    if type(value) is not str:
        raise Unsupported("METHOD_RECEIVER_UNSUPPORTED")
    assert isinstance(value, str)
    simple: dict[str, Callable[..., object]] = {
        "strip": str.strip,
        "lstrip": str.lstrip,
        "rstrip": str.rstrip,
        "startswith": str.startswith,
        "endswith": str.endswith,
        "isdigit": str.isdigit,
    }
    if name in simple:
        return bounded(simple[name](value, *args))
    if name in {"lower", "upper"}:
        return _case_method(name, value, args)
    if name in {"split", "rsplit"}:
        return _split(name, value, args)
    if name == "join":
        return _join(value, args)
    if name == "replace":
        return _replace(value, args)
    raise Unsupported("METHOD_UNSUPPORTED")


def _case_method(name: str, value: str, args: list[Value]) -> Value:
    if args:
        raise ControlledRaise("TypeError")
    operation = str.lower if name == "lower" else str.upper
    # Per-code-point transforms bound the total before the result allocation.
    size = sum(len(operation(char).encode("utf-8")) for char in value)
    _string_length(size)
    return bounded(operation(value))


def _split(name: str, value: str, args: list[Value]) -> Value:
    separator, maximum = _split_args(args)
    pieces = _split_count(value, separator)
    if maximum >= 0:
        pieces = min(pieces, maximum + 1)
    if pieces > 128:
        raise Unsupported("SPLIT_ALLOCATION_BOUND")
    operation = str.split if name == "split" else str.rsplit
    return bounded(operation(value, separator, maximum))


def _split_count(value: str, separator: str | None) -> int:
    if separator is not None:
        return value.count(separator) + 1
    count = 0
    in_word = False
    for char in value:
        if char.isspace():
            in_word = False
        elif not in_word:
            count += 1
            in_word = True
    return count


def _join(value: str, args: list[Value]) -> Value:
    items = _one(args)
    if not isinstance(items, (list, tuple, str, dict)):
        raise ControlledRaise("TypeError")
    if any(type(item) is not str for item in items):
        raise ControlledRaise("TypeError")
    strings = cast(list[str], list(items))
    size = sum(len(item.encode("utf-8")) for item in strings)
    size += len(value.encode("utf-8")) * max(0, len(strings) - 1)
    _string_length(size)
    return bounded(value.join(strings))


def _replace(value: str, args: list[Value]) -> Value:
    if len(args) not in {2, 3} or type(args[0]) is not str or type(args[1]) is not str:
        raise ControlledRaise("TypeError")
    old, new = args[0], args[1]
    count = args[2] if len(args) == 3 else -1
    if type(count) not in {int, bool}:
        raise ControlledRaise("TypeError")
    count = cast(int, count)
    occurrences = value.count(old)
    if count >= 0:
        occurrences = min(occurrences, count)
    size = len(value.encode("utf-8")) + occurrences * (
        len(new.encode("utf-8")) - len(old.encode("utf-8"))
    )
    _string_length(size)
    return bounded(value.replace(old, new, count))


def _sequence_concatenate(left: Value, right: Value) -> Value:
    if not isinstance(left, (list, tuple)) or not isinstance(right, (list, tuple)):
        raise ControlledRaise("TypeError")
    if len(left) + len(right) > 128:
        raise Unsupported("SEQUENCE_ALLOCATION_BOUND")
    if isinstance(left, tuple) and isinstance(right, tuple):
        return bounded(left + right)
    if isinstance(left, list) and isinstance(right, list):
        return bounded(left + right)
    raise ControlledRaise("TypeError")


def _split_args(args: list[Value]) -> tuple[str | None, int]:
    if len(args) > 2:
        raise ControlledRaise("TypeError")
    separator = args[0] if args else None
    maximum = args[1] if len(args) == 2 else -1
    if separator is not None and type(separator) is not str:
        raise ControlledRaise("TypeError")
    if type(maximum) not in {int, bool}:
        raise ControlledRaise("TypeError")
    if separator == "":
        raise ControlledRaise("ValueError")
    return separator, cast(int, maximum)
