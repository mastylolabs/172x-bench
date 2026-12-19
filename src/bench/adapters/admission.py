"""Immutable reviewed admission records, bound to exact source and evidence bytes."""

import hashlib
import os
import stat
from pathlib import Path

from bench.exceptions import BenchError
from bench.runtime.validation import object_json
from bench.types import JSONObject

REQUIRED_EVIDENCE = frozenset(
    {
        "account_guard_no_model",
        "genuine_product_fixture",
        "independent_qa",
        "postimplementation_security",
    }
)


def reviewed_admission(resources: Path, implementation_sha256: str) -> tuple[bool, list[str]]:
    path = resources / "reviewed-admission.json"
    record = object_json(_read_regular(path))
    _record_valid(record)
    if record["admitted"] is False:
        return False, []
    if record["implementation_sha256"] != implementation_sha256:
        raise BenchError("ADMISSION_SOURCE_DRIFT")
    evidence = record["evidence"]
    if not isinstance(evidence, dict) or set(evidence) != REQUIRED_EVIDENCE:
        raise BenchError("ADMISSION_EVIDENCE_MISSING")
    identities = [
        _evidence(resources, kind, item, implementation_sha256)
        for kind, item in evidence.items()
        if isinstance(item, dict)
    ]
    if len(identities) != len(REQUIRED_EVIDENCE):
        raise BenchError("ADMISSION_EVIDENCE_INVALID")
    return True, identities


def _record_valid(record: JSONObject) -> None:
    required = {"schema_version", "profile_id", "admitted", "implementation_sha256", "evidence"}
    if set(record) != required:
        raise BenchError("ADMISSION_RECORD_INVALID")
    facts = (
        type(record["schema_version"]) is int,
        record["schema_version"] == 1,
        record["profile_id"] == "codex-dynamic-product-v1",
        type(record["admitted"]) is bool,
    )
    if not all(facts):
        raise BenchError("ADMISSION_RECORD_INVALID")


def _evidence(resources: Path, kind: str, entry: JSONObject, implementation: str) -> str:
    if set(entry) != {"sha256", "path"} or not isinstance(entry["sha256"], str):
        raise BenchError("ADMISSION_EVIDENCE_INVALID")
    digest, path = entry["sha256"], entry["path"]
    expected = "reviews/" + digest + ".json"
    valid = (
        path == expected,
        len(digest) == 64,
        all(char in "0123456789abcdef" for char in digest),
    )
    if not all(valid):
        raise BenchError("ADMISSION_EVIDENCE_PATH_INVALID")
    target = resources / expected
    if not stat.S_ISDIR(target.parent.lstat().st_mode):
        raise BenchError("ADMISSION_EVIDENCE_PATH_INVALID")
    data = _read_regular(target)
    if hashlib.sha256(data).hexdigest() != digest:
        raise BenchError("ADMISSION_EVIDENCE_DRIFT")
    receipt = object_json(data)
    if not all(
        (
            receipt.get("implementation_sha256") == implementation,
            receipt.get("accepted") is True,
            receipt.get("review_kind") == kind,
            type(receipt.get("schema_version")) is int,
            receipt.get("schema_version") == 1,
        )
    ):
        raise BenchError("ADMISSION_EVIDENCE_NOT_ACCEPTED")
    return digest


def _read_regular(path: Path) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        # Installed wheels on Linux (e.g. uv default hardlink mode) have st_nlink >= 2.
        if not all((stat.S_ISREG(info.st_mode), info.st_size <= 1048576)):
            raise BenchError("ADMISSION_RECORD_INVALID")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            data = stream.read(1048577)
        after = os.fstat(fd)
        if len(data) != info.st_size or (info.st_dev, info.st_ino, info.st_mtime_ns) != (
            after.st_dev,
            after.st_ino,
            after.st_mtime_ns,
        ):
            raise BenchError("ADMISSION_RECORD_CHANGED")
        return data
    finally:
        os.close(fd)
