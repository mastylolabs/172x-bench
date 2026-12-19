"""Retire exact positively owned controls after immutable artifact publication."""

from pathlib import Path
from typing import cast
from uuid import uuid4

from pydantic import Field

from bench.exceptions import BenchError
from bench.jsonio import bytes_sha256, canonical_bytes
from bench.models import ArtifactPayload, StrictModel
from bench.protocols import AttemptContext, ExecutionResult, PreparedRetirement
from bench.runtime.cancellation import cancellation_requested
from bench.runtime.capture_pack import INDEX_BYTE_LIMIT, load_packed
from bench.runtime.capture_verify import range_bytes, verify_original_directory
from bench.runtime.ownership import verify_root
from bench.runtime.retirement_files import (
    MANIFEST_BYTE_LIMIT,
    RetirementRoot,
    manifest_root,
    retire_manifest,
)
from bench.runtime.validation import object_json
from bench.types import Hash, JSONObject, RecordID, uuid4_id


class RetirementIntent(StrictModel):
    schema_version: int = Field(ge=1, le=1)
    attempt_id: RecordID
    sealed_result_sha256: Hash
    roots: list[RetirementRoot] = Field(min_length=1, max_length=16)


def retire_sealed(
    context: AttemptContext, execution: ExecutionResult
) -> tuple[ArtifactPayload, ...]:
    """Internal direct probe; the runner durably journals preparation before acknowledgement."""
    prepared = prepare_retirement(context, execution)
    if prepared is None:
        return ()
    retire_prepared(context, prepared.intent)
    return (prepared.receipt,)


def prepare_retirement(
    context: AttemptContext, execution: ExecutionResult
) -> PreparedRetirement | None:
    if execution.result.capture.teardown_verified is not True:
        raise BenchError("SEALED_RUNTIME_TERMINATION_UNKNOWN")
    artifacts = {item.artifact_id + ".raw": item.data for item in execution.artifacts}
    expected = dict(artifacts)
    ranges = _sealed_ranges(execution, artifacts)
    roots = [
        item for item in execution.result.runtime_inventory if item.get("kind") == "capture_root"
    ]
    if not roots:
        _require_no_effect_preflight(execution)
        return None
    verified = [_verified_root(context, row, expected, artifacts, ranges) for row in roots]
    if expected:
        raise BenchError("SEALED_CAPTURE_UNMATCHED_ARTIFACT")
    intent = RetirementIntent(
        schema_version=1,
        attempt_id=context.attempt.attempt_id,
        sealed_result_sha256=bytes_sha256(canonical_bytes(execution.result)),
        roots=[manifest_root(path, marker) for marker, path in verified],
    )
    _recheck_capture(context, roots, intent, artifacts, ranges)
    if len(canonical_bytes(intent)) > MANIFEST_BYTE_LIMIT:
        raise BenchError("POST_SEAL_MANIFEST_BOUND")
    return _prepared_receipt(context, intent)


def _prepared_receipt(context: AttemptContext, intent: RetirementIntent) -> PreparedRetirement:
    receipt = {
        "operation": "post_seal_capture_retirement",
        "attempt_id": context.attempt.attempt_id,
        "roots": [{"root_owner": root.owner, "absent": True} for root in intent.roots],
    }
    return PreparedRetirement(
        cast(JSONObject, intent.model_dump(mode="json")),
        ArtifactPayload(
            str(uuid4()),
            "runtime_retirement",
            canonical_bytes(receipt),
            "bench_observed",
            "trusted_control_fact",
        ),
    )


def _recheck_capture(
    context: AttemptContext,
    roots: list[JSONObject],
    intent: RetirementIntent,
    artifacts: dict[str, bytes],
    ranges: dict[str, JSONObject],
) -> None:
    expected = dict(artifacts)
    for row, root in zip(roots, intent.roots, strict=True):
        marker, path = _verified_root(context, row, expected, artifacts, ranges)
        if root.owner != marker or root.path != str(path):
            raise BenchError("POST_SEAL_ROOT_DRIFT")
    if expected:
        raise BenchError("SEALED_CAPTURE_UNMATCHED_ARTIFACT")


def _require_no_effect_preflight(execution: ExecutionResult) -> None:
    if (
        execution.result.runtime_inventory
        != [{"kind": "preflight", "external_effects": False, "runtime_root_created": False}]
        or execution.result.process != "failed_to_start"
    ):
        raise BenchError("SEALED_RUNTIME_ROOT_UNAVAILABLE")


def retire_prepared(context: AttemptContext, value: JSONObject) -> None:
    intent = RetirementIntent.model_validate_json(canonical_bytes(value))
    if intent.attempt_id != context.attempt.attempt_id:
        raise BenchError("POST_SEAL_ATTEMPT_MISMATCH")
    for root in intent.roots:
        retire_manifest(context, root)
        _require_absent(Path(root.path))


def _sealed_ranges(
    execution: ExecutionResult, artifacts: dict[str, bytes]
) -> dict[str, JSONObject]:
    ranges: dict[str, JSONObject] = {}
    for item in execution.artifacts:
        if item.kind != "raw_frame_index":
            continue
        index = object_json(item.data, INDEX_BYTE_LIMIT)
        rows = index.get("frames")
        if not isinstance(rows, list):
            raise BenchError("SEALED_FRAME_INDEX_INVALID")
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("frame_id"), str):
                raise BenchError("SEALED_FRAME_INDEX_INVALID")
            identity = cast(str, row["frame_id"])
            range_bytes(row, artifacts)
            if identity in ranges:
                raise BenchError("SEALED_FRAME_INDEX_DUPLICATE")
            ranges[identity] = row
    return ranges


def verify_journal_payloads(path: Path, payloads: tuple[ArtifactPayload, ...]) -> None:
    """Internal no-model probe uses the same full private-byte retirement proof."""
    artifacts = {item.artifact_id + ".raw": item.data for item in payloads}
    ranges: dict[str, JSONObject] = {}
    for item in payloads:
        if item.kind == "raw_frame_index":
            rows = object_json(item.data, INDEX_BYTE_LIMIT).get("frames")
            if not isinstance(rows, list):
                raise BenchError("SEALED_FRAME_INDEX_INVALID")
            for row in rows:
                if not isinstance(row, dict) or not isinstance(row.get("frame_id"), str):
                    raise BenchError("SEALED_FRAME_INDEX_INVALID")
                ranges[cast(str, row["frame_id"])] = row
    _verify_capture(path, dict(artifacts), artifacts, ranges)


def _verified_root(
    context: AttemptContext,
    row: JSONObject,
    expected: dict[str, bytes],
    artifacts: dict[str, bytes],
    ranges: dict[str, JSONObject],
) -> tuple[JSONObject, Path]:
    value = row.get("path")
    if not isinstance(value, str):
        raise BenchError("SEALED_RUNTIME_ROOT_UNAVAILABLE")
    path = Path(value)
    marker = verify_root(path, context)
    if row.get("owner") != marker or not (
        row.get("sealed") is True or row.get("sealed_prefix") is True
    ):
        raise BenchError("SEALED_RUNTIME_ROOT_DRIFT")
    for child in sorted(path.iterdir()):
        if child.name in {"owner.json", "inventory.json"}:
            continue
        if child.name == "cancel.json":
            cancellation_requested(path, context.attempt.attempt_id)
        elif child.name == "capture" or child.name.startswith("recovery-"):
            _verify_capture(child, expected, artifacts, ranges)
        else:
            raise BenchError("SEALED_RUNTIME_UNKNOWN_CHILD")
    return marker, path


def _verify_capture(
    path: Path,
    expected: dict[str, bytes],
    artifacts: dict[str, bytes],
    ranges: dict[str, JSONObject],
) -> None:
    if path.name != "capture":
        uuid4_id(path.name.removeprefix("recovery-"))
    verify_original_directory(path, ranges, artifacts)
    for payload in load_packed(path / "packed"):
        name = payload.artifact_id + ".raw"
        if expected.get(name) != payload.data:
            raise BenchError("SEALED_CAPTURE_UNMATCHED_ARTIFACT")
        del expected[name]


def _require_absent(path: Path) -> None:
    try:
        path.lstat()
    except FileNotFoundError:
        return
    raise BenchError("SEALED_RUNTIME_RETIREMENT_UNKNOWN")
