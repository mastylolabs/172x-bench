"""Synthetic lifecycle boundaries; these tests never launch Docker or the official client."""

import hashlib
import os
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import cast
from uuid import uuid4

import pytest
from core_support import SuccessfulExecutor, create_workspace, freeze_workspace
from test_adapter_runtime import broker

from bench.adapters import registry
from bench.adapters.account_probe import GuardProbeContract
from bench.adapters.admission import REQUIRED_EVIDENCE, reviewed_admission
from bench.adapters.auth_reference import AuthReference
from bench.adapters.codex import CodexExecutor, LiveSession
from bench.adapters.controls import config_receipt
from bench.adapters.qualification import QualificationContract
from bench.adapters.rpc import AppServerRPC
from bench.exceptions import BenchError
from bench.jsonio import canonical_bytes
from bench.models import ArtifactPayload
from bench.protocols import AttemptContext
from bench.runner import RunService
from bench.runtime.cancellation import cancellation_requested, request_cancel
from bench.runtime.capture import CaptureJournal
from bench.runtime.capture_verify import range_bytes
from bench.runtime.guest import GuestRuntime, OwnedContainer
from bench.runtime.ownership import RuntimeRoot, retire_private_tree
from bench.runtime.recovery import recover_owned
from bench.runtime.retirement import retire_sealed
from bench.runtime.supervision import Deadline, ProcessOutput, ProcessSupervisor
from bench.runtime.validation import object_json
from bench.types import JSONObject


@pytest.fixture
def context(tmp_path: Path) -> AttemptContext:
    workspace = create_workspace(tmp_path, ["approval-publish"], repetitions=1)
    freeze_workspace(workspace)
    state = workspace.read()
    assert state.frozen_plan is not None
    _, value = RunService(workspace, SuccessfulExecutor())._reserve(
        state.version, state.frozen_plan.schedule[0], None, time.monotonic() + 60
    )
    return value


@contextmanager
def local_rpc(tmp_path: Path) -> Iterator[AppServerRPC]:
    tool = broker(tmp_path)
    supervisor = ProcessSupervisor()
    process = supervisor.start([sys.executable, "-c", "import time; time.sleep(20)"])
    rpc = AppServerRPC(process, tool.journal, tool, Deadline(time.monotonic() + 5))
    try:
        yield rpc
    finally:
        rpc.close()
        supervisor.stop(process, Deadline(time.monotonic() + 2))
        for pipe in (process.stdin, process.stdout, process.stderr):
            if pipe is not None:
                pipe.close()


def account_message(identity: int) -> JSONObject:
    return {
        "id": identity,
        "result": {
            "requiresOpenaiAuth": True,
            "account": {"type": "chatgpt", "email": "PRIVATE_EMAIL", "planType": "plus"},
        },
    }


def test_resolved_startup_id_cannot_refresh_guard_again(tmp_path: Path) -> None:
    with local_rpc(tmp_path) as rpc:
        rpc.methods[1] = rpc.pending_methods[1] = "account/read"
        rpc.route(canonical_bytes(account_message(1)) + b"\n")
        assert rpc.replies[1]["decision"] == "ALLOW"
        assert 1 not in rpc.pending_methods
        rpc.replies.pop(1)
        rpc.route(b'{"id":1,"result":{"token":"PRIVATE_STALE_TOKEN"}}\n')
        assert 1 not in rpc.replies
        data = b"\n".join(item.data for item in rpc.journal.payloads)
        assert b"OMITTED_STALE_STARTUP_METADATA" in data
        assert b"PRIVATE_" not in data


def test_unknown_response_id_never_correlates_as_account_metadata(tmp_path: Path) -> None:
    with local_rpc(tmp_path) as rpc:
        rpc.methods[1] = rpc.pending_methods[1] = "account/read"
        with pytest.raises(BenchError, match="CLIENT_ENVELOPE_UNSUPPORTED"):
            rpc.route(canonical_bytes(account_message(2)) + b"\n")
        assert 1 in rpc.pending_methods and rpc.replies == {}
        assert not any(b"PRIVATE_EMAIL" in item.data for item in rpc.journal.payloads)


@pytest.mark.parametrize(
    "message",
    [{"id": True, "result": {}}, {"id": 2, "result": {}}, {"id": 1, "result": {}, "error": {}}],
)
def test_config_requires_exact_pending_envelope(message: JSONObject) -> None:
    assert config_receipt(message, 1, 1.0)["decision"] == "REFUSED_CONTROL_DRIFT"


def test_source_binding_covers_template_grader_types_and_corpus() -> None:
    inventory = registry.source_inventory()
    for name in (
        "context.py",
        "grading.py",
        "models.py",
        "types.py",
        "jsonio.py",
        "paths.py",
        "cases.py",
        "corpus_data.py",
        "guest-context-template-v1.txt",
    ):
        assert name in inventory
    assert any(name.startswith("corpus/") for name in inventory)
    assert not any("reviewed-admission" in name or "/reviews/" in name for name in inventory)


def test_source_drift_changes_qualification_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    original = registry._source_bytes
    identity = registry.implementation_hash()

    def changed(path: Path) -> bytes:
        value = original(path)
        return value + b"synthetic source drift" if path.name == "context.py" else value

    monkeypatch.setattr(registry, "_source_bytes", changed)
    assert registry.implementation_hash() != identity


def scope(context: AttemptContext) -> QualificationContract:
    return QualificationContract(
        hashlib.sha256(uuid4().bytes).hexdigest(),
        registry.implementation_hash(),
        context.workspace_id,
        context.attempt.attempt_id,
        context.case.manifest_sha256,
        context.case.context.rendered_sha256,
        time.time() + 120.0,
        "a" * 64,
    )


@pytest.mark.parametrize(
    "field,value,code",
    [
        ("maximum_turns", True, "QUALIFICATION_TURN_BOUND_INVALID"),
        ("schema_version", True, "QUALIFICATION_SCHEMA_INVALID"),
        ("expires_at_epoch", float("nan"), "QUALIFICATION_EXPIRY_INVALID"),
        ("expires_at_epoch", time.time() + 7200.0, "QUALIFICATION_EXPIRY_INVALID"),
    ],
)
def test_qualification_refuses_unbounded_or_ambiguous_contract(
    context: AttemptContext, field: str, value: object, code: str
) -> None:
    candidate = scope(context)
    if field == "maximum_turns":
        candidate = replace(candidate, maximum_turns=cast(int, value))
    elif field == "schema_version":
        candidate = replace(candidate, schema_version=cast(int, value))
    else:
        candidate = replace(candidate, expires_at_epoch=cast(float, value))
    with pytest.raises(BenchError, match=code):
        candidate.reserve(context)


def test_qualification_is_one_use_and_has_no_provider_effect(
    context: AttemptContext, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    candidate = scope(context)
    candidate.reserve(context)
    with pytest.raises(BenchError, match="QUALIFICATION_ALREADY_CONSUMED"):
        candidate.reserve(context)
    marker = tmp_path / ("172x-bench-qualification-" + candidate.scope_id) / "consumed.json"
    assert marker.lstat().st_mode & 0o777 == 0o600


def test_durable_cancel_is_idempotent_and_exactly_owned(
    context: AttemptContext, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    root = RuntimeRoot(context, registry.implementation_hash())
    try:
        assert not cancellation_requested(root.path, context.attempt.attempt_id)
        assert request_cancel(context) == [root.path]
        assert request_cancel(context) == [root.path]
        assert cancellation_requested(root.path, context.attempt.attempt_id)
        with pytest.raises(BenchError, match="CANCEL_INTENT_INVALID"):
            cancellation_requested(root.path, str(uuid4()))
    finally:
        retire_private_tree(root.path)


def test_recovery_retains_exact_raw_prefix_and_post_seal_retires_owned_root(
    context: AttemptContext, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    root = RuntimeRoot(context, registry.implementation_hash())
    root.update(host_closed=True)
    journal = CaptureJournal(root.path / "capture")
    original = b'  {"method":"rawResponseItem/completed","opaque":"RAW_SENTINEL"} \n'
    raw_id = journal.retain("provider_raw", original)
    execution = recover_owned(context, Path("/synthetic-never-invoked-docker"))
    assert execution.result.process == "interrupted"
    assert execution.result.capture.teardown_verified
    assert _recovered_frame(execution.artifacts, raw_id) == original
    receipts = retire_sealed(context, execution)
    assert len(receipts) == 1 and b'"absent":true' in receipts[0].data
    with pytest.raises(FileNotFoundError):
        root.path.lstat()


def test_recovery_does_not_signal_live_or_reused_pid(
    context: AttemptContext, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    root = RuntimeRoot(context, registry.implementation_hash())
    root.update(host_pid=os.getpid())
    try:
        result = recover_owned(context, Path("/synthetic-never-invoked-docker")).result
        assert result.process == "termination_unknown" and not result.capture.teardown_verified
    finally:
        retire_private_tree(root.path)


def test_pending_creation_cannot_claim_teardown(tmp_path: Path) -> None:
    runtime = GuestRuntime(
        Path("/synthetic-never-invoked-docker"),
        "workspace",
        "attempt",
        CaptureJournal(tmp_path / "capture"),
        Deadline(time.monotonic() + 5),
        ProcessSupervisor(),
    )
    runtime.volume_requested = True
    with pytest.raises(BenchError, match="PENDING_VOLUME_TERMINATION_UNKNOWN"):
        runtime.teardown()
    runtime.volume_requested = False
    runtime.pending_containers["exact-pending-name"] = "task"
    with pytest.raises(BenchError, match="PENDING_CONTAINER_TERMINATION_UNKNOWN"):
        runtime.teardown()


def test_no_model_probe_contract_rejects_boolean_turn_count_before_consumption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    candidate = GuardProbeContract(
        "a" * 64, registry.implementation_hash(), "b" * 64, time.time() + 120.0, maximum_turns=False
    )
    with pytest.raises(BenchError, match="GUARD_PROBE_SCOPE_INVALID"):
        candidate.reserve()
    assert not list(tmp_path.glob("172x-bench-account-probe-*"))


def test_startup_only_rpc_refuses_every_critical_method_before_broker_effect(
    tmp_path: Path,
) -> None:
    with local_rpc(tmp_path) as rpc:
        rpc.broker = None
        frame = b'{"method":"item/tool/call","params":{"arguments":{"reason":"RAW"}}}\n'
        with pytest.raises(BenchError, match="ACCOUNT_PROBE_CRITICAL_METHOD_FORBIDDEN"):
            rpc.route(frame)
        assert any(item.data == frame for item in rpc.journal.payloads)


def test_cold_doctor_resolves_owned_executable_symlink_without_a_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable = tmp_path / "synthetic-executable"
    executable.write_bytes(b"x" * 1048576)
    executable.chmod(0o700)
    link = tmp_path / "synthetic-path-entry"
    link.symlink_to(executable)
    monkeypatch.setattr(
        "bench.adapters.registry.shutil.which", lambda name: str(link) if name == "codex" else None
    )
    assert registry._which("codex") == executable
    observation = registry.doctor()
    assert observation["binary_matches"] is False
    assert observation["live_checks"] == "not_performed"


def test_exact_recorded_resource_absence_is_idempotent_without_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = GuestRuntime(
        Path("/synthetic-never-invoked-docker"),
        "workspace",
        "attempt",
        CaptureJournal(tmp_path / "capture"),
        Deadline(time.monotonic() + 5),
        ProcessSupervisor(),
    )
    identity = "a" * 64
    runtime.containers[identity] = OwnedContainer(
        identity, "original-name", "task", "created", "image"
    )
    calls: list[list[str]] = []

    def already_absent(args: list[str]) -> ProcessOutput:
        calls.append(args)
        return ProcessOutput(1, b"", b"Error: No such object: " + identity.encode())

    monkeypatch.setattr(runtime, "command", already_absent)
    runtime.remove(identity)
    assert not runtime.containers and len(calls) == 1
    assert calls[0][0] == "inspect"


def test_volume_absence_accepts_exact_lowercase_docker_error_and_refuses_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = GuestRuntime(
        Path("/synthetic-never-invoked-docker"),
        "workspace",
        "attempt",
        CaptureJournal(tmp_path / "capture"),
        Deadline(time.monotonic() + 5),
        ProcessSupervisor(),
    )
    output = ProcessOutput(
        1,
        b"[]",
        ("Error response from daemon: get " + runtime.volume + ": no such volume").encode(),
    )
    monkeypatch.setattr(runtime, "command", lambda _args: output)
    assert runtime._probe(["volume", "inspect", runtime.volume], runtime.volume) is None
    output = ProcessOutput(1, b"", b"daemon unavailable")
    with pytest.raises(BenchError, match="OWNED_RESOURCE_PRESENCE_UNKNOWN"):
        runtime._probe(["volume", "inspect", runtime.volume], runtime.volume)


def test_private_auth_reference_never_reads_or_retires_original_contents(tmp_path: Path) -> None:
    target = tmp_path / "synthetic-auth-target"
    target.write_bytes(b"SYNTHETIC_ONLY_NEVER_REAL_AUTH")
    target.chmod(0o600)
    before = target.lstat()
    reference = AuthReference(tmp_path / "private", target)
    receipt = reference.close()
    assert receipt["auth_reference_absent"] is True
    assert receipt["original_target_cleanup"] == "never_selected"
    assert target.lstat().st_ino == before.st_ino
    assert b"SYNTHETIC" not in canonical_bytes(receipt)


def test_reviewed_receipts_bind_each_kind_and_exact_source(tmp_path: Path) -> None:
    reviews = tmp_path / "reviews"
    reviews.mkdir()
    implementation = "a" * 64
    evidence: JSONObject = {}
    for kind in sorted(REQUIRED_EVIDENCE):
        # Synthetic acceptance only in this isolated validator fixture.
        data = canonical_bytes(
            {
                "schema_version": 1,
                "review_kind": kind,
                "implementation_sha256": implementation,
                "accepted": True,
            }
        )
        identity = hashlib.sha256(data).hexdigest()
        (reviews / (identity + ".json")).write_bytes(data)
        evidence[kind] = {"sha256": identity, "path": "reviews/" + identity + ".json"}
    record = {
        "schema_version": 1,
        "profile_id": "codex-dynamic-product-v1",
        "admitted": True,
        "implementation_sha256": implementation,
        "evidence": evidence,
    }
    (tmp_path / "reviewed-admission.json").write_bytes(canonical_bytes(record))
    assert reviewed_admission(tmp_path, implementation)[0]
    with pytest.raises(BenchError, match="ADMISSION_SOURCE_DRIFT"):
        reviewed_admission(tmp_path, "b" * 64)
    evidence["independent_qa"] = evidence["genuine_product_fixture"]
    (tmp_path / "reviewed-admission.json").write_bytes(canonical_bytes(record))
    with pytest.raises(BenchError, match="ADMISSION_EVIDENCE_NOT_ACCEPTED"):
        reviewed_admission(tmp_path, implementation)


def _recovered_frame(payloads: tuple[ArtifactPayload, ...], identity: str) -> bytes:
    artifacts = {item.artifact_id + ".raw": item.data for item in payloads}
    for item in payloads:
        if item.kind == "raw_frame_index":
            index = object_json(item.data, 4194304)
            for row in cast(list[JSONObject], index["frames"]):
                if row["frame_id"] == identity:
                    return range_bytes(row, artifacts)
    raise AssertionError("Original frame missing")


def _closure_wire(delta: str) -> bytes:
    return (
        canonical_bytes({"method": "item/agentMessage/delta", "params": {"delta": delta}}) + b"\n"
    )


@contextmanager
def exited_rpc(tmp_path: Path, data: bytes) -> Iterator[tuple[AppServerRPC, ProcessSupervisor]]:
    tool = broker(tmp_path)
    supervisor = ProcessSupervisor()
    source = "import os;os.write(1,bytes.fromhex(" + repr(data.hex()) + "))"
    process = supervisor.start([sys.executable, "-c", source])
    process.wait(timeout=2)
    rpc = AppServerRPC(process, tool.journal, tool, Deadline(time.monotonic() + 2))
    rpc.terminal = {"id": "synthetic-turn", "status": "completed"}
    try:
        yield rpc, supervisor
    finally:
        rpc.close()
        if process in supervisor.live:
            supervisor.stop(process, Deadline(time.monotonic() + 2))
        for pipe in (process.stdin, process.stdout, process.stderr):
            if pipe is not None and not pipe.closed:
                pipe.close()


def test_close_handle_drains_exited_producer_kernel_tail_before_reconcile(
    context: AttemptContext, tmp_path: Path
) -> None:
    first, tail = _closure_wire("FIRST"), _closure_wire("TAIL_AFTER_EXIT")
    with exited_rpc(tmp_path, first + tail) as (rpc, supervisor):
        assert rpc.process.poll() == 0 and not rpc.stdout_eof
        assert rpc.broker is not None
        runtime = rpc.broker.runtime
        runtime.deadline = Deadline(time.monotonic() + 2)
        session = LiveSession(context, rpc.journal, runtime, supervisor, host=rpc.process, rpc=rpc)
        CodexExecutor()._close_client_handle(session)
        assert rpc.stdout_eof and rpc.stderr_eof and not rpc.frames and not rpc.buffer
        assert any(item.data == tail for item in rpc.journal.payloads)
        rpc.reconcile()
        assert rpc.journal.channels["provider_raw"] == "complete"
        assert not supervisor.live


def test_complete_critical_json_without_final_lf_is_retained_but_never_complete(
    tmp_path: Path,
) -> None:
    tail = _closure_wire("EXACT_TRUNCATED_FRAME").removesuffix(b"\n")
    with exited_rpc(tmp_path, tail) as (rpc, _supervisor):
        assert not rpc.drain(Deadline(time.monotonic() + 2))
        assert rpc.stdout_eof and rpc.stderr_eof and bytes(rpc.buffer) == tail
        assert any(item.data == tail for item in rpc.journal.payloads)
        with pytest.raises(BenchError, match="CLIENT_CAPTURE_NOT_CLOSED"):
            rpc.reconcile()
        assert rpc.journal.channels["provider_raw"] == "incomplete"


def test_private_unknown_truncated_metadata_is_omitted_before_persistence(tmp_path: Path) -> None:
    private = b'{"id":99,"result":{"account":{"token":"PRIVATE_FRAGMENT_SENTINEL"'
    with exited_rpc(tmp_path, private) as (rpc, _supervisor):
        assert not rpc.drain(Deadline(time.monotonic() + 2))
        assert rpc.stdout_eof and rpc.stderr_eof
        assert all(b"PRIVATE_FRAGMENT_SENTINEL" not in item.data for item in rpc.journal.payloads)
        with pytest.raises(BenchError, match="CLIENT_CAPTURE_NOT_CLOSED"):
            rpc.reconcile()


def test_terminal_without_observed_stdout_eof_cannot_prove_channel_complete(
    tmp_path: Path,
) -> None:
    with local_rpc(tmp_path) as rpc:
        rpc.terminal = {"id": "synthetic-turn", "status": "completed"}
        assert not rpc.drain(Deadline(time.monotonic() + 0.02))
        assert not rpc.stdout_eof
        with pytest.raises(BenchError, match="CLIENT_CAPTURE_NOT_CLOSED"):
            rpc.reconcile()
        assert rpc.journal.channels["provider_raw"] == "incomplete"


def test_conflicting_terminal_in_exited_tail_is_retained_and_capture_incomplete(
    tmp_path: Path,
) -> None:
    frame = (
        canonical_bytes(
            {
                "method": "turn/completed",
                "params": {
                    "threadId": "synthetic-thread",
                    "turn": {"id": "synthetic-turn", "status": "failed"},
                },
            }
        )
        + b"\n"
    )
    with exited_rpc(tmp_path, frame) as (rpc, _supervisor):
        rpc.thread_id, rpc.turn_id = "synthetic-thread", "synthetic-turn"
        assert not rpc.drain(Deadline(time.monotonic() + 2))
        assert rpc.stdout_eof and rpc.stderr_eof
        assert any(item.data == frame for item in rpc.journal.payloads)
        assert rpc.terminal == {"id": "synthetic-turn", "status": "completed"}
        assert rpc.journal.channels["provider_raw"] == "incomplete"
