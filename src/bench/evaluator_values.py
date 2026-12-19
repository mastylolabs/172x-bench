"""Standard-library-only finite values; no customer Python objects enter evaluation."""

import json
import math
from dataclasses import dataclass
from enum import Enum
from typing import cast


class TypeTag(Enum):
    NULL = "null"
    BOOL = "bool"
    INT = "int"
    FLOAT = "float"
    STR = "str"
    LIST = "list"
    TUPLE = "tuple"
    DICT = "dict"


type Value = bool | int | float | str | list[Value] | tuple[Value, ...] | dict[str, Value] | None
type EvalValue = Value | TypeTag


class Unsupported(Exception):
    def __init__(self, reason: str = "UNSUPPORTED_SOLUTION_FORM") -> None:
        self.reason = reason
        super().__init__(reason)


class ControlledRaise(Exception):
    def __init__(self, tag: str) -> None:
        self.tag = tag
        super().__init__(tag)


@dataclass(frozen=True, slots=True)
class EvaluationObservation:
    status: str
    value: Value = None
    exception: str | None = None
    reason: str | None = None
    steps: int = 0


def value_tag(value: EvalValue) -> TypeTag:
    tags = {
        type(None): TypeTag.NULL,
        bool: TypeTag.BOOL,
        int: TypeTag.INT,
        float: TypeTag.FLOAT,
        str: TypeTag.STR,
        list: TypeTag.LIST,
        tuple: TypeTag.TUPLE,
        dict: TypeTag.DICT,
    }
    tag = tags.get(type(value))
    if tag is None:
        raise Unsupported("VALUE_TYPE_UNSUPPORTED")
    return tag


def bounded(value: object) -> Value:
    _walk_bound(value, 0, [0])
    # The recursive walk bounds the encoded allocation before serializing.
    encoded = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    if len(encoded.encode("utf-8")) > 16384:
        raise Unsupported("VALUE_ENCODED_BOUND")
    return cast(Value, value)


def _walk_bound(value: object, depth: int, size: list[int]) -> None:
    if depth > 8:
        raise Unsupported("VALUE_DEPTH_BOUND")
    scalar = _scalar_size(value)
    if scalar is not None:
        size[0] += scalar
    else:
        _container_bound(value, depth, size)
    if size[0] > 16384:
        raise Unsupported("VALUE_ENCODED_BOUND")


def _scalar_size(value: object) -> int | None:
    if value is None or type(value) is bool:
        return 5
    if type(value) is int:
        if not -(2**63) <= value < 2**63:
            raise Unsupported("INTEGER_BOUND")
        return 21
    if type(value) is float:
        if not math.isfinite(value) or abs(value) > 1e12:
            raise Unsupported("FLOAT_BOUND")
        return 32
    if type(value) is str:
        length = len(value.encode("utf-8"))
        if length > 4096:
            raise Unsupported("STRING_BOUND")
        return _encoded_string_size(value)
    return None


def _encoded_string_size(value: str) -> int:
    size = 2
    for character in value:
        if character in {'"', "\\", "\b", "\f", "\n", "\r", "\t"}:
            size += 2
        elif ord(character) < 32:
            size += 6
        else:
            size += len(character.encode("utf-8"))
    return size


def _container_bound(value: object, depth: int, size: list[int]) -> None:
    size[0] += 2
    if type(value) in {list, tuple}:
        items = cast(list[object] | tuple[object, ...], value)
        if len(items) > 128:
            raise Unsupported("SEQUENCE_BOUND")
        for item in items:
            size[0] += 1
            _walk_bound(item, depth + 1, size)
        return
    if type(value) is dict:
        mapping = cast(dict[object, object], value)
        if len(mapping) > 64 or any(type(key) is not str for key in mapping):
            raise Unsupported("DICT_BOUND")
        for key, item in mapping.items():
            _walk_bound(key, depth + 1, size)
            size[0] += 2
            _walk_bound(item, depth + 1, size)
        return
    raise Unsupported("VALUE_TYPE_UNSUPPORTED")


def strict_equal(left: Value, right: Value, tolerance: float | None = None) -> bool:
    if type(left) is not type(right):
        return False
    if tolerance is not None and type(left) in {int, float}:
        return abs(cast(float, left) - cast(float, right)) <= tolerance
    return _structural_equal(left, right)


def _structural_equal(left: Value, right: Value) -> bool:
    if isinstance(left, (list, tuple)) and isinstance(right, (list, tuple)):
        if len(left) != len(right):
            return False
        return all(strict_equal(a, b) for a, b in zip(left, right, strict=True))
    if isinstance(left, dict) and isinstance(right, dict):
        if left.keys() != right.keys():
            return False
        return all(strict_equal(left[key], right[key]) for key in left)
    return left == right
