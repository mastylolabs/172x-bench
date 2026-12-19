"""Strict bounded JSON and canonical domain-separated content identities."""

import hashlib
import json
import os
import stat
from pathlib import Path
from typing import cast

from pydantic import BaseModel, ValidationError

from bench.exceptions import BenchError, StorageError
from bench.types import JSONObject, JSONValue


def _pairs(pairs: list[tuple[str, JSONValue]]) -> JSONObject:
    result: JSONObject = {}
    for key, value in pairs:
        if key in result:
            raise BenchError("JSON_DUPLICATE_KEY")
        result[key] = value
    return result


def _nonfinite(_value: str) -> JSONValue:
    raise BenchError("JSON_NONFINITE")


def parse_json(data: bytes, limit: int = 1048576) -> JSONValue:
    if len(data) > limit:
        raise BenchError("JSON_TOO_LARGE")
    try:
        value = json.loads(
            data.decode("utf-8"), object_pairs_hook=_pairs, parse_constant=_nonfinite
        )
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise BenchError("JSON_INVALID") from exc
    return cast(JSONValue, value)


def canonical_bytes(value: object) -> bytes:
    if isinstance(value, BaseModel):
        value = value.model_dump(mode="json", by_alias=True)
    try:
        return json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeError, RecursionError) as exc:
        raise BenchError("CANONICAL_JSON_INVALID") from exc


def bytes_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def digest(domain: str, value: object, exclude: tuple[str, ...] = ()) -> str:
    if isinstance(value, BaseModel):
        value = value.model_dump(mode="json", by_alias=True)
    if isinstance(value, dict):
        value = {key: item for key, item in value.items() if key not in exclude}
    return bytes_sha256(domain.encode("ascii") + b"\0" + canonical_bytes(value))


def validate_model[ModelT: BaseModel](
    data: bytes, model_type: type[ModelT], limit: int = 1048576
) -> ModelT:
    value = parse_json(data, limit)
    try:
        return model_type.model_validate(value)
    except ValidationError as exc:
        raise BenchError("SCHEMA_INVALID", model_type.__name__) from exc


def read_regular(path: Path, limit: int) -> bytes:
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise StorageError("INPUT_OPEN_REFUSED") from exc
    try:
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > limit:
            raise BenchError("INPUT_FILE_UNSUPPORTED")
        data = _read_bounded_descriptor(descriptor, limit)
        after = os.fstat(descriptor)
        if len(data) != before.st_size or (before.st_ino, before.st_size, before.st_mtime_ns) != (
            after.st_ino,
            after.st_size,
            after.st_mtime_ns,
        ):
            raise BenchError("INPUT_CHANGED_OR_OVERSIZED")
        return data
    except OSError as exc:
        raise StorageError("INPUT_READ_FAILED") from exc
    finally:
        os.close(descriptor)


def load_model[ModelT: BaseModel](
    path: Path, model_type: type[ModelT], limit: int = 1048576
) -> ModelT:
    return validate_model(read_regular(path, limit), model_type, limit)


def _read_bounded_descriptor(descriptor: int, limit: int) -> bytes:
    chunks = []
    remaining = limit + 1
    while remaining:
        chunk = os.read(descriptor, min(65536, remaining))
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)
