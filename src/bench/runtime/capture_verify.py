"""Prove every private frame against sealed raw archives before owned retirement."""

import hashlib
from pathlib import Path
from typing import cast

from bench.exceptions import BenchError
from bench.jsonio import canonical_bytes
from bench.runtime.capture_files import owned_bytes, owned_directory
from bench.runtime.capture_pack import FRAME_COUNT_LIMIT, INDEX_BYTE_LIMIT, RAW_BYTE_LIMIT
from bench.runtime.validation import object_json
from bench.types import JSONObject, uuid4_id


def range_bytes(row: JSONObject, artifacts: dict[str, bytes]) -> bytes:
    _validate_range_row(row)
    identity = cast(str, row["artifact_id"])
    offset, length = cast(int, row["offset"]), cast(int, row["byte_length"])
    body = artifacts.get(identity + ".raw")
    if body is None or offset + length > len(body):
        raise BenchError("SEALED_FRAME_RANGE_MISSING")
    data = body[offset : offset + length]
    if hashlib.sha256(data).hexdigest() != row["sha256"]:
        raise BenchError("SEALED_FRAME_RANGE_DRIFT")
    return data


def _validate_range_row(row: JSONObject) -> None:
    for name in ("frame_id", "artifact_id"):
        value = row.get(name)
        if not isinstance(value, str):
            raise BenchError("SEALED_FRAME_INDEX_INVALID")
        uuid4_id(value)
    for name in ("offset", "byte_length"):
        value = row.get(name)
        if type(value) is not int or not 0 <= value <= RAW_BYTE_LIMIT:
            raise BenchError("SEALED_FRAME_INDEX_INVALID")


def verify_original_directory(
    path: Path, ranges: dict[str, JSONObject], artifacts: dict[str, bytes]
) -> None:
    owned_directory(path)
    index = owned_bytes(path / "frames.jsonl", INDEX_BYTE_LIMIT)
    rows = [object_json(line) for line in index.splitlines()]
    originals = {cast(str, row["frame_id"]) + ".raw": row for row in rows}
    permitted = {"frames.jsonl", "packed", *originals}
    if len(rows) > FRAME_COUNT_LIMIT or any(item.name not in permitted for item in path.iterdir()):
        raise BenchError("SEALED_CAPTURE_UNKNOWN_CHILD")
    for name, private in originals.items():
        _verify_original(path / name, private, ranges, artifacts)


def _verify_original(
    path: Path, private: JSONObject, ranges: dict[str, JSONObject], artifacts: dict[str, bytes]
) -> None:
    identity = cast(str, private["frame_id"])
    sealed = ranges.get(identity)
    if sealed is None:
        raise BenchError("SEALED_CAPTURE_UNMATCHED_FRAME")
    projection = {
        key: value for key, value in sealed.items() if key not in {"artifact_id", "offset"}
    }
    if canonical_bytes(projection) != canonical_bytes(private):
        raise BenchError("SEALED_CAPTURE_INDEX_DRIFT")
    if owned_bytes(path, RAW_BYTE_LIMIT) != range_bytes(sealed, artifacts):
        raise BenchError("SEALED_CAPTURE_DRIFT")
