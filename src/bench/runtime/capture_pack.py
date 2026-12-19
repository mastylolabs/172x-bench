"""Lossless bounded channel archives with original frame byte-range identities."""

import hashlib
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import cast
from uuid import uuid4

from bench.exceptions import BenchError
from bench.jsonio import canonical_bytes
from bench.models import ArtifactPayload
from bench.runtime.capture_files import owned_bytes, owned_directory
from bench.runtime.validation import object_json
from bench.types import JSONObject, uuid4_id

RAW_BYTE_LIMIT = 56 * 1048576
INDEX_BYTE_LIMIT = 4 * 1048576
RESULT_BYTE_LIMIT = 2 * 1048576
FRAME_COUNT_LIMIT = 4096
NORMAL_FRAME_LIMIT = 3900
DEDICATED_LIMIT = 48
ARCHIVE_LIMIT = 32
PAYLOAD_LIMIT = 95
DEDICATED_CHANNELS = frozenset(
    {
        "raw_tool_requests",
        "broker_requests",
        "snapshot_source",
        "observer_stdout",
        "observer_stderr",
        "guest_exec_stdout",
        "guest_exec_stderr",
    }
)


@dataclass(frozen=True, slots=True)
class CapturedFrame:
    payload: ArtifactPayload
    dedicated: bool


def frame_identity(frame: CapturedFrame, sequence: int) -> JSONObject:
    item = frame.payload
    return {
        "sequence": sequence,
        "frame_id": item.artifact_id,
        "channel": item.kind,
        "byte_length": len(item.data),
        "sha256": hashlib.sha256(item.data).hexdigest(),
        "origin": item.origin,
        "content_trust": item.content_trust,
        "dedicated": frame.dedicated,
    }


def durable_raw(root: Path, name: str, data: bytes) -> None:
    root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(root_fd)
        if not (
            stat.S_ISDIR(info.st_mode)
            and info.st_uid == os.getuid()
            and stat.S_IMODE(info.st_mode) == 0o700
        ):
            raise BenchError("CAPTURE_ROOT_NOT_OWNED")
        fd = os.open(
            name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=root_fd
        )
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.fsync(root_fd)
    finally:
        os.close(root_fd)


def pack_frames(root: Path, frames: list[CapturedFrame]) -> tuple[ArtifactPayload, ...]:
    groups = _archive_groups(frames)
    payloads = [frame.payload for frame in frames if frame.dedicated]
    ranges: dict[str, tuple[str, int]] = {}
    for group in groups.values():
        identity = str(uuid4())
        body = bytearray()
        for frame in group:
            ranges[frame.payload.artifact_id] = (identity, len(body))
            body.extend(frame.payload.data)
        first = group[0].payload
        payloads.append(
            ArtifactPayload(
                identity, first.kind + ".archive", bytes(body), first.origin, first.content_trust
            )
        )
    index = canonical_bytes({"schema_version": 1, "frames": _range_index(frames, ranges)})
    if len(index) > INDEX_BYTE_LIMIT or len(payloads) + 1 > PAYLOAD_LIMIT:
        raise BenchError("CAPTURE_PACK_BOUND")
    payloads.append(
        ArtifactPayload(
            str(uuid4()), "raw_frame_index", index, "bench_observed", "trusted_control_fact"
        )
    )
    _new_pack_root(root)
    intent = {
        "schema_version": 1,
        "payloads": [_payload_header(item) for item in payloads],
        "index": object_json(index, INDEX_BYTE_LIMIT),
    }
    raw_intent = canonical_bytes(intent)
    if len(raw_intent) > INDEX_BYTE_LIMIT:
        raise BenchError("CAPTURE_PACK_INTENT_BOUND")
    durable_raw(root, "intent.json", raw_intent)
    _publish_planned(root, payloads)
    return tuple(payloads)


def _archive_groups(frames: list[CapturedFrame]) -> dict[tuple[str, str, str], list[CapturedFrame]]:
    groups: dict[tuple[str, str, str], list[CapturedFrame]] = {}
    for frame in frames:
        if not frame.dedicated:
            item = frame.payload
            groups.setdefault((item.kind, item.origin, item.content_trust), []).append(frame)
    if len(groups) > ARCHIVE_LIMIT or sum(frame.dedicated for frame in frames) > DEDICATED_LIMIT:
        raise BenchError("CAPTURE_PACK_BOUND")
    return groups


def _range_index(
    frames: list[CapturedFrame], ranges: dict[str, tuple[str, int]]
) -> list[JSONObject]:
    result: list[JSONObject] = []
    for sequence, frame in enumerate(frames):
        identity = frame.payload.artifact_id
        artifact, offset = (identity, 0) if frame.dedicated else ranges[identity]
        row = frame_identity(frame, sequence)
        row.update({"artifact_id": artifact, "offset": offset})
        result.append(row)
    return result


def load_packed(root: Path) -> tuple[ArtifactPayload, ...]:
    """Stable archive identities survive process death and repeated recovery."""
    owned_directory(root)
    manifest = object_json(owned_bytes(root / "manifest.json", INDEX_BYTE_LIMIT), INDEX_BYTE_LIMIT)
    rows = _header_rows(manifest)
    payloads: list[ArtifactPayload] = []
    for row in rows:
        payloads.append(_packed_payload(root, row))
    _verify_intent_payloads(root, rows, payloads)
    names = {"manifest.json", "intent.json", *(item.artifact_id + ".raw" for item in payloads)}
    if any(item.name not in names for item in root.iterdir()):
        raise BenchError("CAPTURE_PACK_UNKNOWN_CHILD")
    return tuple(payloads)


def _packed_payload(root: Path, row: JSONObject) -> ArtifactPayload:
    identity, kind = row.get("artifact_id"), row.get("kind")
    if not isinstance(identity, str) or not isinstance(kind, str):
        raise BenchError("CAPTURE_PACK_MANIFEST_INVALID")
    if re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", kind) is None:
        raise BenchError("CAPTURE_CHANNEL_INVALID")
    uuid4_id(identity)
    data = owned_bytes(root / (identity + ".raw"), RAW_BYTE_LIMIT)
    if len(data) != row.get("byte_length") or hashlib.sha256(data).hexdigest() != row.get("sha256"):
        raise BenchError("CAPTURE_PACK_DRIFT")
    if row.get("origin") != "bench_observed" or row.get("content_trust") not in {
        "trusted_control_fact",
        "untrusted_task_data",
    }:
        raise BenchError("CAPTURE_PACK_TRUST_INVALID")
    return ArtifactPayload(
        identity,
        kind,
        data,
        "bench_observed",
        "trusted_control_fact"
        if row["content_trust"] == "trusted_control_fact"
        else "untrusted_task_data",
    )


def load_frames(root: Path) -> list[CapturedFrame]:
    owned_directory(root)
    data = owned_bytes(root / "frames.jsonl", INDEX_BYTE_LIMIT)
    rows = [object_json(line) for line in data.splitlines()]
    if len(rows) > FRAME_COUNT_LIMIT:
        raise BenchError("CAPTURE_FRAME_COUNT_BOUND")
    frames = [_loaded_frame(root, row, sequence) for sequence, row in enumerate(rows)]
    names = {"frames.jsonl", "packed", *(item.payload.artifact_id + ".raw" for item in frames)}
    if any(item.name not in names for item in root.iterdir()) or len(names) != len(frames) + 2:
        raise BenchError("CAPTURE_PRIVATE_INDEX_UNKNOWN_CHILD")
    if sum(len(item.payload.data) for item in frames) > RAW_BYTE_LIMIT:
        raise BenchError("CAPTURE_OVERFLOW")
    return frames


def _loaded_frame(root: Path, row: JSONObject, sequence: int) -> CapturedFrame:
    identity, channel = row.get("frame_id"), row.get("channel")
    if not isinstance(identity, str) or not isinstance(channel, str):
        raise BenchError("CAPTURE_PRIVATE_INDEX_INVALID")
    uuid4_id(identity)
    if re.fullmatch(r"[A-Za-z0-9_.:-]{1,56}", channel) is None:
        raise BenchError("CAPTURE_CHANNEL_INVALID")
    data = owned_bytes(root / (identity + ".raw"), RAW_BYTE_LIMIT)
    if (
        row.get("origin") != "bench_observed"
        or row.get("content_trust") not in {"trusted_control_fact", "untrusted_task_data"}
        or type(row.get("dedicated")) is not bool
    ):
        raise BenchError("CAPTURE_PRIVATE_INDEX_INVALID")
    payload = ArtifactPayload(
        identity,
        channel,
        data,
        "bench_observed",
        "trusted_control_fact"
        if row["content_trust"] == "trusted_control_fact"
        else "untrusted_task_data",
    )
    frame = CapturedFrame(payload, row["dedicated"] is True)
    if canonical_bytes(frame_identity(frame, sequence)) != canonical_bytes(row):
        raise BenchError("CAPTURE_PRIVATE_INDEX_DRIFT")
    return frame


def _payload_header(item: ArtifactPayload) -> JSONObject:
    return {
        "artifact_id": item.artifact_id,
        "kind": item.kind,
        "byte_length": len(item.data),
        "sha256": hashlib.sha256(item.data).hexdigest(),
        "origin": item.origin,
        "content_trust": item.content_trust,
    }


def _new_pack_root(root: Path) -> None:
    try:
        root.mkdir(mode=0o700)
    except FileExistsError:
        owned_directory(root)
        if any(root.iterdir()):
            raise BenchError("CAPTURE_PACK_ALREADY_PLANNED") from None


def _publish_planned(root: Path, payloads: list[ArtifactPayload]) -> None:
    names = {"intent.json", "manifest.json", *(item.artifact_id + ".raw" for item in payloads)}
    if any(item.name not in names for item in root.iterdir()):
        raise BenchError("CAPTURE_PACK_UNKNOWN_CHILD")
    for item in payloads:
        _planned_file(root, item.artifact_id + ".raw", item.data)
    manifest = canonical_bytes(
        {"schema_version": 1, "payloads": [_payload_header(item) for item in payloads]}
    )
    _planned_file(root, "manifest.json", manifest)


def _planned_file(root: Path, name: str, data: bytes) -> None:
    try:
        (root / name).lstat()
    except FileNotFoundError:
        durable_raw(root, name, data)
    else:
        if owned_bytes(root / name, max(RAW_BYTE_LIMIT, INDEX_BYTE_LIMIT)) != data:
            raise BenchError("CAPTURE_PACK_PLANNED_DRIFT")


def _read_intent(root: Path) -> JSONObject:
    intent = object_json(owned_bytes(root / "intent.json", INDEX_BYTE_LIMIT), INDEX_BYTE_LIMIT)
    if type(intent.get("schema_version")) is not int or intent["schema_version"] != 1:
        raise BenchError("CAPTURE_PACK_INTENT_INVALID")
    rows, index = intent.get("payloads"), intent.get("index")
    if not isinstance(rows, list) or not isinstance(index, dict) or len(rows) > PAYLOAD_LIMIT:
        raise BenchError("CAPTURE_PACK_INTENT_INVALID")
    if not all(isinstance(row, dict) for row in rows):
        raise BenchError("CAPTURE_PACK_INTENT_INVALID")
    return intent


def resume_packed(root: Path, frames: list[CapturedFrame]) -> tuple[ArtifactPayload, ...]:
    """Adopt only an exact owned pack intent; write only its positively planned missing files."""
    owned_directory(root)
    try:
        (root / "intent.json").lstat()
    except FileNotFoundError:
        return pack_frames(root, frames)
    intent = _read_intent(root)
    index = cast(JSONObject, intent["index"])
    bodies = _planned_bodies(frames, index)
    headers = cast(list[JSONObject], intent["payloads"])
    payloads = [_resumed_payload(header, bodies, index) for header in headers]
    if len({item.artifact_id for item in payloads}) != len(payloads):
        raise BenchError("CAPTURE_PACK_INTENT_INVALID")
    if len([item for item in payloads if item.kind == "raw_frame_index"]) != 1:
        raise BenchError("CAPTURE_PACK_INTENT_INVALID")
    _publish_planned(root, payloads)
    return load_packed(root)


def _planned_bodies(
    frames: list[CapturedFrame], index: JSONObject
) -> dict[str, tuple[bytes, str, str]]:
    rows = index.get("frames")
    if not isinstance(rows, list) or len(rows) != len(frames) or index.get("schema_version") != 1:
        raise BenchError("CAPTURE_PACK_INTENT_INVALID")
    bodies: dict[str, bytearray] = {}
    identities: dict[str, tuple[str, str]] = {}
    for sequence, (frame, row) in enumerate(zip(frames, rows, strict=True)):
        identity, offset = _planned_range(frame, row, sequence)
        body = bodies.setdefault(identity, bytearray())
        if offset != len(body):
            raise BenchError("CAPTURE_PACK_INTENT_DRIFT")
        body.extend(frame.payload.data)
        kind = frame.payload.kind if frame.dedicated else frame.payload.kind + ".archive"
        pair = (kind, frame.payload.content_trust)
        if identities.setdefault(identity, pair) != pair:
            raise BenchError("CAPTURE_PACK_INTENT_DRIFT")
    return {key: (bytes(value), *identities[key]) for key, value in bodies.items()}


def _resumed_payload(
    header: JSONObject, bodies: dict[str, tuple[bytes, str, str]], index: JSONObject
) -> ArtifactPayload:
    identity = header.get("artifact_id")
    if not isinstance(identity, str):
        raise BenchError("CAPTURE_PACK_INTENT_INVALID")
    uuid4_id(identity)
    if header.get("kind") == "raw_frame_index":
        item = ArtifactPayload(
            identity,
            "raw_frame_index",
            canonical_bytes(index),
            "bench_observed",
            "trusted_control_fact",
        )
    else:
        if identity not in bodies:
            raise BenchError("CAPTURE_PACK_INTENT_INVALID")
        data, kind, trust = bodies[identity]
        item = ArtifactPayload(
            identity,
            kind,
            data,
            "bench_observed",
            "trusted_control_fact" if trust == "trusted_control_fact" else "untrusted_task_data",
        )
    if canonical_bytes(_payload_header(item)) != canonical_bytes(header):
        raise BenchError("CAPTURE_PACK_INTENT_DRIFT")
    return item


def _header_rows(manifest: JSONObject) -> list[JSONObject]:
    rows = manifest.get("payloads")
    if type(manifest.get("schema_version")) is not int or manifest["schema_version"] != 1:
        raise BenchError("CAPTURE_PACK_MANIFEST_INVALID")
    if not isinstance(rows, list) or len(rows) > PAYLOAD_LIMIT:
        raise BenchError("CAPTURE_PACK_MANIFEST_INVALID")
    if not all(isinstance(row, dict) for row in rows):
        raise BenchError("CAPTURE_PACK_MANIFEST_INVALID")
    return cast(list[JSONObject], rows)


def _verify_intent_payloads(
    root: Path, rows: list[JSONObject], payloads: list[ArtifactPayload]
) -> None:
    intent = _read_intent(root)
    if canonical_bytes(intent["payloads"]) != canonical_bytes(rows):
        raise BenchError("CAPTURE_PACK_INTENT_DRIFT")
    index_payloads = [item for item in payloads if item.kind == "raw_frame_index"]
    if len(index_payloads) != 1 or index_payloads[0].data != canonical_bytes(intent["index"]):
        raise BenchError("CAPTURE_PACK_INTENT_DRIFT")


def _planned_range(frame: CapturedFrame, row: object, sequence: int) -> tuple[str, int]:
    if not isinstance(row, dict):
        raise BenchError("CAPTURE_PACK_INTENT_INVALID")
    projection = {key: value for key, value in row.items() if key not in {"artifact_id", "offset"}}
    if canonical_bytes(projection) != canonical_bytes(frame_identity(frame, sequence)):
        raise BenchError("CAPTURE_PACK_INTENT_DRIFT")
    identity, offset = row.get("artifact_id"), row.get("offset")
    if not isinstance(identity, str) or type(offset) is not int:
        raise BenchError("CAPTURE_PACK_INTENT_INVALID")
    uuid4_id(identity)
    if frame.dedicated and identity != frame.payload.artifact_id:
        raise BenchError("CAPTURE_PACK_INTENT_DRIFT")
    return identity, offset
