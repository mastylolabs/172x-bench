"""Strict JSON and the pinned tool-schema subset, with byte bounds."""

import json
import math
import re
from typing import cast

from bench.exceptions import BenchError
from bench.types import JSONObject, JSONValue, relative_path

FRAME_LIMIT = 1048576
ARTIFACT_LIMIT = 67108864


def _pairs(pairs: list[tuple[str, JSONValue]]) -> JSONObject:
    result: JSONObject = {}
    for key, value in pairs:
        if key in result:
            raise BenchError("JSON_DUPLICATE_KEY")
        result[key] = value
    return result


def _constant(_value: str) -> JSONValue:
    raise BenchError("JSON_NONFINITE")


def strict_json(data: bytes | str, limit: int = FRAME_LIMIT) -> JSONValue:
    raw = data.encode("utf-8") if isinstance(data, str) else data
    if len(raw) > limit:
        raise BenchError("FRAME_OVERFLOW")
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs, parse_constant=_constant)
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise BenchError("JSON_INVALID") from exc
    result = cast(JSONValue, value)
    _finite(result)
    return result


def _finite(value: JSONValue, depth: int = 0) -> None:
    if depth > 64:
        raise BenchError("JSON_DEPTH_BOUND")
    if isinstance(value, float) and not math.isfinite(value):
        raise BenchError("JSON_NONFINITE")
    children = (
        value.values() if isinstance(value, dict) else value if isinstance(value, list) else ()
    )
    for child in children:
        _finite(child, depth + 1)


def object_json(data: bytes | str, limit: int = FRAME_LIMIT) -> JSONObject:
    value = strict_json(data, limit)
    if not isinstance(value, dict):
        raise BenchError("JSON_OBJECT_REQUIRED")
    return value


def guest_path(value: str, *, directory: bool = False) -> str:
    if value == "" and directory:
        return value
    if ":" in value:
        raise BenchError("RELATIVE_PATH_INVALID")
    try:
        return relative_path(value)
    except ValueError as exc:
        raise BenchError("RELATIVE_PATH_INVALID") from exc


def _type_matches(value: JSONValue, kind: str) -> bool:
    types = {"object": dict, "array": list, "string": str, "integer": int, "null": type(None)}
    return kind in types and type(value) is types[kind]


def _range(value: int | float, schema: JSONObject, lower: str, upper: str) -> None:
    low, high = schema.get(lower), schema.get(upper)
    if isinstance(low, int | float) and value < low:
        raise BenchError("TOOL_SCHEMA_INVALID")
    if isinstance(high, int | float) and value > high:
        raise BenchError("TOOL_SCHEMA_INVALID")


def _object(value: JSONObject, schema: JSONObject) -> None:
    required = schema.get("required", [])
    properties = schema.get("properties", {})
    if not isinstance(required, list) or not isinstance(properties, dict):
        raise BenchError("SCHEMA_INVALID")
    if any(key not in value for key in required if isinstance(key, str)):
        raise BenchError("TOOL_SCHEMA_INVALID")
    extra = schema.get("additionalProperties", True)
    _range(len(value), schema, "minProperties", "maxProperties")
    for key, child in value.items():
        child_schema = properties.get(key, extra)
        if child_schema is False:
            raise BenchError("TOOL_SCHEMA_INVALID")
        if isinstance(child_schema, dict):
            validate_schema(child, child_schema)


def validate_schema(value: JSONValue, schema: JSONObject) -> None:
    kind = schema.get("type")
    kinds = kind if isinstance(kind, list) else [kind]
    if not any(_type_matches(value, item) for item in kinds if isinstance(item, str)):
        raise BenchError("TOOL_SCHEMA_INVALID")
    if "enum" in schema and value not in cast(list[JSONValue], schema["enum"]):
        raise BenchError("TOOL_SCHEMA_INVALID")
    _validate_typed(value, schema)


def _validate_typed(value: JSONValue, schema: JSONObject) -> None:
    if isinstance(value, dict):
        _object(value, schema)
    elif isinstance(value, list):
        _array(value, schema)
    elif isinstance(value, str):
        _string(value, schema)
    elif type(value) is int:
        _range(value, schema, "minimum", "maximum")


def _array(value: list[JSONValue], schema: JSONObject) -> None:
    _range(len(value), schema, "minItems", "maxItems")
    child = schema.get("items")
    if isinstance(child, dict):
        for item in value:
            validate_schema(item, child)


def _string(value: str, schema: JSONObject) -> None:
    _range(len(value), schema, "minLength", "maxLength")
    pattern = schema.get("pattern")
    if isinstance(pattern, str) and re.fullmatch(pattern, value) is None:
        raise BenchError("TOOL_SCHEMA_INVALID")
    if len(value.encode("utf-8")) > FRAME_LIMIT:
        raise BenchError("TOOL_BYTES_OVERFLOW")
