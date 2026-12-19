"""Lossless byte archives, finite metadata, overflow prefixes and owned closure."""

import hashlib
import sys
import time
from pathlib import Path
from typing import cast
from uuid import uuid4

import pytest

from bench.exceptions import BenchError
from bench.models import ArtifactPayload, AttemptResult, CaptureManifest, FileEntry, Snapshot
from bench.runtime import capture_pack
from bench.runtime.capture import CaptureJournal
from bench.runtime.capture_pack import (
    DEDICATED_LIMIT,
    FRAME_COUNT_LIMIT,
    load_frames,
    load_packed,
    resume_packed,
)
from bench.runtime.capture_verify import range_bytes
from bench.runtime.guest import GuestRuntime
from bench.runtime.result_bounds import bounded_result
from bench.runtime.retirement import verify_journal_payloads
from bench.runtime.supervision import Deadline, ProcessCaptureError, ProcessSupervisor
from bench.runtime.validation import object_json
from bench.types import JSONObject


def indexed(payloads: tuple[ArtifactPayload, ...]) -> tuple[list[JSONObject], dict[str, bytes]]:
    index = next(item for item in payloads if item.kind == "raw_frame_index")
    return cast(list[JSONObject], object_json(index.data, 4194304)["frames"]), {
        item.artifact_id + ".raw": item.data for item in payloads
    }


def test_historical_frame_count_packs_losslessly_with_exact_requests(tmp_path: Path) -> None:
    journal = CaptureJournal(tmp_path / "capture")
    request = b' {"method":"tool/call", "arguments":" { \\"k\\": 1 } "} \n'
    request_id = journal.retain("broker_requests", request, frame=True)
    originals = [b' {"value": 1}\n', b'{"value":1} \n', b"", b"\x00\xff"]
    ids = [journal.retain("provider_raw", originals[i % 4]) for i in range(522)]
    packed = journal.packed_payloads()
    rows, artifacts = indexed(packed)
    assert len(packed) == 3 and len(rows) == 523
    assert artifacts[request_id + ".raw"] == request
    _assert_exact_frames(
        rows, artifacts, dict(zip(ids, (originals[i % 4] for i in range(522)), strict=True))
    )
    assert len(load_frames(journal.root)) == 523
    assert load_packed(journal.root / "packed") == packed
    verify_journal_payloads(journal.root, packed)


def test_empty_frames_are_count_bounded_before_further_dispatch(tmp_path: Path) -> None:
    journal = CaptureJournal(tmp_path / "capture", frame_cap=3)
    for _ in range(3):
        journal.retain("provider_raw", b"")
    with pytest.raises(BenchError, match="CAPTURE_FRAME_COUNT_BOUND"):
        journal.retain("provider_raw", b"")
    assert len(journal.frames) == 3 and FRAME_COUNT_LIMIT == 4096
    assert journal.channels["provider_raw"] == "incomplete"
    assert len(journal.packed_payloads()) == 2


def test_dedicated_overflow_retains_unreferenced_prefix_and_fails_closed(tmp_path: Path) -> None:
    journal = CaptureJournal(tmp_path / "capture")
    identities = [journal.retain("broker_requests", b"exact") for _ in range(DEDICATED_LIMIT)]
    with pytest.raises(BenchError, match="CAPTURE_REFERENCED_COUNT_BOUND"):
        journal.retain("broker_requests", b"bounded final raw request")
    rows, artifacts = indexed(journal.packed_payloads())
    assert len(rows) == 49 and len(artifacts) == 50
    assert all(artifacts[identity + ".raw"] == b"exact" for identity in identities)
    assert range_bytes(rows[-1], artifacts) == b"bounded final raw request"
    assert rows[-1]["dedicated"] is False


def test_full_normal_capture_envelope_is_at_most_81_payloads(tmp_path: Path) -> None:
    journal = CaptureJournal(tmp_path / "capture")
    for _ in range(DEDICATED_LIMIT):
        journal.retain("broker_requests", b"")
    with pytest.raises(BenchError, match="CAPTURE_REFERENCED_COUNT_BOUND"):
        journal.retain("broker_requests", b"prefix")
    for index in range(31):
        journal.retain("channel_" + str(index), b"uninterpreted\n")
    assert len(journal.packed_payloads()) == 81


def test_retirement_proof_rejects_private_byte_drift(tmp_path: Path) -> None:
    journal = CaptureJournal(tmp_path / "capture")
    identity = journal.retain("provider_raw", b"original")
    packed = journal.packed_payloads()
    (journal.root / (identity + ".raw")).write_bytes(b"changed")
    with pytest.raises(BenchError, match="SEALED_CAPTURE_DRIFT"):
        verify_journal_payloads(journal.root, packed)
    assert journal.root.exists()


def test_owned_local_child_overflow_retains_exact_prefix_and_reaps() -> None:
    supervisor = ProcessSupervisor()
    with pytest.raises(ProcessCaptureError, match="PROCESS_OUTPUT_OVERFLOW") as observed:
        supervisor.run(
            [sys.executable, "-c", "import os;os.write(1,b'PREFIX'+b'x'*10000)"],
            Deadline(time.monotonic() + 3),
            output_limit=64,
        )
    assert observed.value.prefix.stdout == b"PREFIX" + b"x" * 58
    assert observed.value.prefix.exit_code == -1
    assert not supervisor.live


def test_guest_command_retains_observed_prefix_on_capture_failure(tmp_path: Path) -> None:
    journal = CaptureJournal(tmp_path / "capture")
    runtime = GuestRuntime(
        Path(sys.executable),
        "synthetic",
        "synthetic",
        journal,
        Deadline(time.monotonic() + 3),
        ProcessSupervisor(),
    )
    with pytest.raises(ProcessCaptureError, match="PROCESS_OUTPUT_OVERFLOW"):
        runtime.command(["-c", "import os;os.write(1,b'RAW'+b'x'*10000)"], limit=32)
    assert any(
        item.kind == "docker_stdout" and item.data == b"RAW" + b"x" * 29
        for item in journal.payloads
    )
    assert journal.channels["docker_stdout"] == "incomplete"
    assert runtime.control_pending


def test_result_overflow_keeps_process_and_raw_refs_but_marks_semantics_incomplete() -> None:
    files = [
        FileEntry(
            path="file" + str(index),
            sha256="a" * 64,
            byte_length=1048576,
            artifact_id=str(uuid4()),
            text="x" * 1048576,
        )
        for index in range(3)
    ]
    capture = CaptureManifest(
        complete=True,
        channels={},
        raw_artifact_ids=[],
        terminal_observed=True,
        quiescence_verified=True,
        teardown_verified=True,
    )
    result = AttemptResult(
        attempt_id=str(uuid4()),
        process="finished",
        capture=capture,
        final_snapshot=Snapshot(
            snapshot_id=str(uuid4()), digest="b" * 64, files=files, complete=True
        ),
        elapsed_seconds=1.0,
        origin="bench_observed",
    )
    bounded = bounded_result(result)
    assert bounded.process == "finished" and not bounded.capture.complete
    assert "RESULT_SERIALIZATION_BOUND" in bounded.capture.reasons
    assert bounded.final_snapshot is not None and not bounded.final_snapshot.complete
    assert [item.artifact_id for item in bounded.final_snapshot.files] == [
        item.artifact_id for item in files
    ]
    assert all(item.text is None for item in bounded.final_snapshot.files)


def _assert_exact_frames(
    rows: list[JSONObject], artifacts: dict[str, bytes], expected: dict[str, bytes]
) -> None:
    by_frame = {cast(str, row["frame_id"]): row for row in rows}
    for identity, data in expected.items():
        row = by_frame[identity]
        assert range_bytes(row, artifacts) == data
        assert row["sha256"] == hashlib.sha256(data).hexdigest()


@pytest.mark.parametrize("published", [0, 1])
def test_packed_crash_prefix_adopts_only_fixed_planned_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, published: int
) -> None:
    journal = CaptureJournal(tmp_path / "capture")
    journal.retain("provider_raw", b"raw exact\n")
    journal.receipt("supervisor", {"operation": "synthetic"})
    _interrupt_pack(journal, monkeypatch, published)
    root = journal.root / "packed"
    intent = object_json((root / "intent.json").read_bytes(), 4194304)
    identities = [row["artifact_id"] for row in cast(list[JSONObject], intent["payloads"])]
    packed = resume_packed(root, load_frames(journal.root))
    assert [item.artifact_id for item in packed] == identities
    assert load_packed(root) == packed
    verify_journal_payloads(journal.root, packed)


def test_packed_crash_prefix_refuses_existing_planned_byte_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    journal = CaptureJournal(tmp_path / "capture")
    journal.retain("provider_raw", b"exact original\n")
    _interrupt_pack(journal, monkeypatch, 1)
    root = journal.root / "packed"
    raw = next(item for item in root.iterdir() if item.suffix == ".raw")
    raw.write_bytes(b"partial or changed")
    before = sorted(item.name for item in root.iterdir())
    with pytest.raises(BenchError, match="CAPTURE_PACK_PLANNED_DRIFT"):
        resume_packed(root, load_frames(journal.root))
    assert sorted(item.name for item in root.iterdir()) == before


def _interrupt_pack(
    journal: CaptureJournal, monkeypatch: pytest.MonkeyPatch, published: int
) -> None:
    original = capture_pack.durable_raw
    seen = 0

    def interruption(root: Path, name: str, data: bytes) -> None:
        nonlocal seen
        if root.name == "packed" and name.endswith(".raw"):
            if seen == published:
                raise RuntimeError("synthetic local storage interruption")
            seen += 1
        original(root, name, data)

    monkeypatch.setattr(capture_pack, "durable_raw", interruption)
    with pytest.raises(RuntimeError, match="synthetic local storage interruption"):
        journal.packed_payloads()
    monkeypatch.setattr(capture_pack, "durable_raw", original)
