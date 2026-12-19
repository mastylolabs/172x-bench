"""Crash recovery of exact owned roots/resources, with no model replay or PID kill."""

import os
import re
import stat
from pathlib import Path
from typing import cast
from uuid import uuid4

from bench.adapters.auth_reference import auth_metadata
from bench.exceptions import BenchError
from bench.models import ArtifactPayload, AttemptResult, CaptureManifest
from bench.protocols import AttemptContext, ExecutionResult
from bench.runtime.capture import CaptureJournal
from bench.runtime.capture_pack import (
    FRAME_COUNT_LIMIT,
    PAYLOAD_LIMIT,
    RAW_BYTE_LIMIT,
    load_frames,
    pack_frames,
    resume_packed,
)
from bench.runtime.guest import GuestRuntime, OwnedContainer
from bench.runtime.ownership import (
    RuntimeRoot,
    discover_roots,
    read_owned,
    retire_private_tree,
    verify_root,
)
from bench.runtime.supervision import Deadline, ProcessSupervisor
from bench.types import JSONObject, JSONValue, uuid4_id


def recover_owned(context: AttemptContext, docker: Path) -> ExecutionResult:
    roots = discover_roots(context)
    inventory: list[JSONObject] = []
    payloads: list[ArtifactPayload] = []
    closed = bool(roots)
    if len(roots) != 1:
        closed = False
        inventory = [
            {"kind": "capture_root", "path": str(path), "termination": "unknown"} for path in roots
        ]
    else:
        try:
            rows, artifacts = _recover_root(roots[0], context, docker)
            inventory.extend(rows)
            payloads.extend(artifacts)
        except (BenchError, OSError, ValueError):
            closed = False
            inventory.append(
                {"kind": "capture_root", "path": str(roots[0]), "termination": "unknown"}
            )
    capture = CaptureManifest(
        complete=False,
        channels={"provider_raw": "incomplete"},
        raw_artifact_ids=[item.artifact_id for item in payloads],
        terminal_observed=False,
        quiescence_verified=False,
        teardown_verified=closed,
        reasons=["RECOVERED_PREFIX_NO_PROVIDER_REPLAY" if closed else "OWNED_TERMINATION_UNKNOWN"],
    )
    result = AttemptResult(
        attempt_id=context.attempt.attempt_id,
        process="interrupted" if closed else "termination_unknown",
        capture=capture,
        final_snapshot=None,
        elapsed_seconds=0.0,
        origin="bench_observed",
        runtime_inventory=inventory,
    )
    return ExecutionResult(result, tuple(payloads))


def _host_absent(ledger: JSONObject) -> bool:
    if ledger.get("host_closed") is True:
        return True
    pid = ledger.get("host_pid")
    if pid is None:
        return ledger.get("host_start_requested") is not True
    if type(pid) is not int or pid <= 0:
        return False
    try:
        # Signal zero checks presence and grants no termination authority. An existing
        # or reused PID remains unknown; recovery never sends it a stop/kill signal.
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    return False


def _recover_root(
    path: Path, context: AttemptContext, docker: Path
) -> tuple[list[JSONObject], tuple[ArtifactPayload, ...]]:
    marker = verify_root(path, context)
    ledger = read_owned(path / "inventory.json")
    if not _host_absent(ledger):
        raise BenchError("RECOVERY_HOST_TERMINATION_UNKNOWN")
    prefixes, frame_count = _raw_prefixes(path)
    root = RuntimeRoot.restore(context, path)
    if ledger.get("recovery_closed") is not True:
        if len(prefixes) + 5 > PAYLOAD_LIMIT or frame_count >= FRAME_COUNT_LIMIT:
            raise BenchError("RECOVERY_CAPTURE_CAPACITY_UNAVAILABLE")
        capture = CaptureJournal(
            path / ("recovery-" + str(uuid4())),
            limit=1048576,
            frame_cap=min(196, FRAME_COUNT_LIMIT - frame_count),
        )
        capture.emergency = True
        capture.receipt("supervisor", {"operation": "recovery_intent", "owner": marker})
        runtime = _restore_runtime(context, docker, marker, ledger, capture, root)
        runtime.teardown()
        _retire_reference(path, ledger)
        for name in ("private-client", "trusted-cwd"):
            child = path / name
            try:
                child.lstat()
            except FileNotFoundError:
                continue
            retire_private_tree(child)
        capture.receipt(
            "recovery_receipt",
            {
                "operation": "owned_recovery",
                "provider_replay": False,
                "resource_teardown": True,
                "host_pid_signalled": False,
            },
        )
        prefixes = (*prefixes, *capture.packed_payloads())
        root.update(recovery_closed=True)
    return [
        {
            "kind": "capture_root",
            "path": str(path),
            "owner": marker,
            "sealed_prefix": True,
            "runtime_terminated": True,
            "omitted_original_raw_bytes": 0,
        }
    ], prefixes


def _raw_prefixes(root: Path) -> tuple[tuple[ArtifactPayload, ...], int]:
    directories = _capture_directories(root)
    result: list[ArtifactPayload] = []
    frame_count, byte_count = 0, 0
    for directory in directories:
        if directory.name != "capture":
            uuid4_id(directory.name.removeprefix("recovery-"))
        frames = load_frames(directory)
        frame_count += len(frames)
        byte_count += sum(len(item.payload.data) for item in frames)
        if frame_count > FRAME_COUNT_LIMIT or byte_count > RAW_BYTE_LIMIT:
            raise BenchError("RECOVERY_CAPTURE_PREFIX_BOUND")
        packed = directory / "packed"
        try:
            packed.lstat()
        except FileNotFoundError:
            payloads = pack_frames(packed, frames)
        else:
            payloads = resume_packed(packed, frames)
        result.extend(payloads)
        if len(result) > PAYLOAD_LIMIT:
            raise BenchError("RECOVERY_CAPTURE_CAPACITY_UNAVAILABLE")
    return tuple(result), frame_count


def _capture_directories(root: Path) -> list[Path]:
    return sorted(
        item
        for item in root.iterdir()
        if item.name == "capture" or item.name.startswith("recovery-")
    )


def _restore_runtime(
    context: AttemptContext,
    docker: Path,
    marker: JSONObject,
    ledger: JSONObject,
    capture: CaptureJournal,
    root: RuntimeRoot,
) -> GuestRuntime:
    runtime = GuestRuntime(
        docker,
        context.workspace_id,
        context.attempt.attempt_id,
        capture,
        Deadline(context.absolute_deadline),
        ProcessSupervisor(),
        root.resources,
    )
    rows = ledger.get("resources")
    if not isinstance(rows, list):
        raise BenchError("RECOVERY_INVENTORY_INVALID")
    if not rows:
        return runtime
    _restore_volume(runtime, context, marker, rows)
    for row in rows:
        if not isinstance(row, dict):
            raise BenchError("RECOVERY_ROLE_UNKNOWN")
        if row.get("kind") == "container":
            _restore_container(runtime, row)
        elif row.get("kind") != "volume":
            raise BenchError("RECOVERY_ROLE_UNKNOWN")
    return runtime


def _restore_volume(
    runtime: GuestRuntime, context: AttemptContext, marker: JSONObject, rows: list[JSONValue]
) -> None:
    volume = _volume_row(rows)
    labels = volume.get("labels")
    if not isinstance(labels, dict) or not all(isinstance(value, str) for value in labels.values()):
        raise BenchError("RECOVERY_LABELS_INVALID")
    runtime.labels = cast(dict[str, str], labels)
    expected_labels = {
        "172x.bench.workspace": context.workspace_id,
        "172x.bench.attempt": context.attempt.attempt_id,
        "172x.bench.nonce": marker["nonce"],
        "172x.bench.profile": "codex-dynamic-product-v1",
    }
    if runtime.labels != expected_labels:
        raise BenchError("RECOVERY_LABELS_FOREIGN")
    runtime.volume = cast(str, volume["name"])
    if runtime.volume != "172x-bench-" + str(marker["nonce"]):
        raise BenchError("RECOVERY_VOLUME_FOREIGN")
    runtime.volume_requested = True
    runtime.volume_created = cast(str | None, volume["created"])
    if runtime.volume_created is None:
        raise BenchError("RECOVERY_PENDING_VOLUME_UNKNOWN")


def _volume_row(rows: list[JSONValue]) -> JSONObject:
    volumes = [item for item in rows if isinstance(item, dict) and item.get("kind") == "volume"]
    if len(volumes) != 1:
        raise BenchError("RECOVERY_VOLUME_IDENTITY_UNKNOWN")
    volume = volumes[0]
    if set(volume) != {"kind", "name", "labels", "created"}:
        raise BenchError("RECOVERY_VOLUME_IDENTITY_INVALID")
    if not isinstance(volume["name"], str):
        raise BenchError("RECOVERY_VOLUME_IDENTITY_INVALID")
    return volume


def _restore_container(runtime: GuestRuntime, row: JSONObject) -> None:
    required = {"kind", "id", "name", "role", "created", "image_id", "labels"}
    if set(row) != required or any(not isinstance(row[key], str) for key in required - {"labels"}):
        raise BenchError("RECOVERY_CONTAINER_INVALID")
    if row["labels"] != runtime.labels or row["role"] not in {
        "task",
        "reader",
        "writer",
        "check",
        "grader",
    }:
        raise BenchError("RECOVERY_CONTAINER_FOREIGN")
    item = OwnedContainer(
        cast(str, row["id"]),
        cast(str, row["name"]),
        row["role"],
        cast(str, row["created"]),
        cast(str, row["image_id"]),
    )
    if re.fullmatch(r"[a-f0-9]{64}", item.container_id) is None:
        raise BenchError("RECOVERY_CONTAINER_ID_INVALID")
    runtime.containers[item.container_id] = item
    if runtime.image_id is not None and runtime.image_id != item.image_id:
        raise BenchError("RECOVERY_IMAGE_DRIFT")
    runtime.image_id = item.image_id


def _retire_reference(path: Path, ledger: JSONObject) -> None:
    reference = path / "private-client" / "auth.json"
    try:
        ref_info = reference.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISLNK(ref_info.st_mode):
        raise BenchError("RECOVERY_AUTH_REFERENCE_UNKNOWN")
    target = ledger.get("auth_target")
    if not isinstance(target, str) or str(reference.readlink()) != target:
        raise BenchError("RECOVERY_AUTH_REFERENCE_MISMATCH")
    ownership = ledger.get("auth_reference")
    if not isinstance(ownership, dict):
        raise BenchError("RECOVERY_AUTH_REFERENCE_UNKNOWN")
    info, directory = reference.lstat(), reference.parent.lstat()
    expected = {
        "device": info.st_dev,
        "inode": info.st_ino,
        "directory_device": directory.st_dev,
        "directory_inode": directory.st_ino,
    }
    if not all(
        (
            ownership == expected,
            stat.S_ISDIR(directory.st_mode),
            directory.st_uid == os.getuid(),
            stat.S_IMODE(directory.st_mode) == 0o700,
        )
    ):
        raise BenchError("RECOVERY_AUTH_REFERENCE_NOT_OWNED")
    auth_metadata(Path(target))
    reference.unlink()
