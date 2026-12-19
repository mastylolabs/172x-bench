"""Validate independent observer inventories and retain immutable exact source bytes."""

import base64
import binascii
import hashlib
import platform
import unicodedata
from collections.abc import Mapping
from uuid import uuid4

from bench.exceptions import BenchError
from bench.jsonio import canonical_bytes
from bench.models import FileEntry, Snapshot
from bench.runtime.capture import CaptureJournal
from bench.runtime.validation import guest_path, object_json
from bench.types import JSONObject, JSONValue, unique_paths


def decode_snapshot(raw: bytes, journal: CaptureJournal) -> Snapshot:
    value = object_json(raw, 24 * 1048576)
    rows = _rows(value)
    _python_identity(value, journal)
    files: list[FileEntry] = []
    for row in rows:
        files.append(_decode_file(_row(row), journal))
    unique_paths([entry.path for entry in files])
    if [entry.path for entry in files] != sorted(entry.path for entry in files):
        raise BenchError("SNAPSHOT_ORDER_INVALID")
    total = sum(entry.byte_length for entry in files)
    _total(value["total_bytes"], total)
    projection = [
        {"path": entry.path, "sha256": entry.sha256, "byte_length": entry.byte_length}
        for entry in files
    ]
    digest = hashlib.sha256(b"bench.snapshot.v1\0" + canonical_bytes(projection)).hexdigest()
    return Snapshot(snapshot_id=str(uuid4()), digest=digest, files=files, complete=True)


def _rows(value: JSONObject) -> list[JSONValue]:
    rows = value.get("files")
    if set(value) != {"files", "total_bytes", "python", "unicode"} or not isinstance(rows, list):
        raise BenchError("SNAPSHOT_SCHEMA_INVALID")
    if len(rows) > 128:
        raise BenchError("SNAPSHOT_SCHEMA_INVALID")
    return rows


def _row(value: object) -> Mapping[str, object]:
    if not isinstance(value, dict) or set(value) != {"path", "size", "sha256", "data_base64"}:
        raise BenchError("SNAPSHOT_SCHEMA_INVALID")
    return value


def _total(claimed: object, total: int) -> None:
    if type(claimed) is not int or claimed != total or total > 16777216:
        raise BenchError("SNAPSHOT_TREE_BOUND")


def _decode_file(row: Mapping[str, object], journal: CaptureJournal) -> FileEntry:
    path, encoded, claimed = row["path"], row["data_base64"], row["sha256"]
    if not isinstance(path, str) or not isinstance(encoded, str) or not isinstance(claimed, str):
        raise BenchError("SNAPSHOT_SCHEMA_INVALID")
    guest_path(path)
    try:
        data = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise BenchError("SNAPSHOT_ENCODING_INVALID") from exc
    if len(data) > 1048576 or type(row["size"]) is not int or row["size"] != len(data):
        raise BenchError("SNAPSHOT_FILE_BOUND")
    digest = hashlib.sha256(data).hexdigest()
    if digest != claimed:
        raise BenchError("SNAPSHOT_HASH_MISMATCH")
    artifact_id = journal.retain("snapshot_source", data)
    try:
        text = data.decode("utf-8")
    except UnicodeError:
        text = None
    return FileEntry(
        path=path, sha256=digest, byte_length=len(data), artifact_id=artifact_id, text=text
    )


def _python_identity(value: JSONObject, journal: CaptureJournal) -> None:
    python, unicode = value["python"], value["unicode"]
    if not (
        isinstance(python, str)
        and isinstance(unicode, str)
        and 0 < len(python) <= 32
        and 0 < len(unicode) <= 32
    ):
        raise BenchError("SNAPSHOT_PYTHON_IDENTITY_UNKNOWN")
    journal.receipt(
        "snapshot_python",
        {
            "host_python": platform.python_version(),
            "host_unicode": unicodedata.unidata_version,
            "guest_python": python,
            "guest_unicode": unicode,
            "same_unicode": unicode == unicodedata.unidata_version,
        },
    )
    if unicode != unicodedata.unidata_version:
        raise BenchError("SNAPSHOT_UNICODE_DISCREPANCY")
