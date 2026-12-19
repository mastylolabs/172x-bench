"""Zero-provider preflight and exact actual retirement crash-boundary regressions."""

import os
import time
from pathlib import Path
from typing import cast

import pytest
from core_support import create_workspace, freeze_workspace, synthetic_profile

from bench.adapters.codex import CodexExecutor
from bench.capacity import POST_SEAL_INTENT_ALLOWANCE
from bench.exceptions import BenchError, StorageError
from bench.jsonio import canonical_bytes
from bench.models import (
    AdapterProfile,
    AttemptResult,
    FileIdentity,
    WorkspaceState,
)
from bench.protocols import AttemptContext, ExecutionResult
from bench.runner import RunService
from bench.runtime import retirement_files
from bench.runtime.capture import CaptureJournal
from bench.runtime.capture_pack import FRAME_COUNT_LIMIT, PAYLOAD_LIMIT
from bench.runtime.ownership import RuntimeRoot, retire_private_tree
from bench.runtime.recovery import recover_owned
from bench.runtime.retirement_files import MANIFEST_BYTE_LIMIT, Entry, RetirementRoot
from bench.types import JSONObject
from bench.workspace import STATE_LIMIT, Workspace, WorkspaceTransaction


class TestActualExecutor(CodexExecutor):
    __test__ = False

    @property
    def profile(self) -> AdapterProfile:
        return synthetic_profile()

    def recover(self, context: AttemptContext) -> ExecutionResult:
        execution = super().recover(context)
        return ExecutionResult(
            execution.result.model_copy(update={"origin": context.attempt.origin}),
            execution.artifacts,
        )


def preflight_failure(monkeypatch: pytest.MonkeyPatch, failure: str) -> TestActualExecutor:
    monkeypatch.setattr("bench.adapters.codex.platform.system", lambda: "Darwin")
    monkeypatch.setattr("bench.adapters.codex.platform.machine", lambda: "arm64")
    if failure == "platform":
        monkeypatch.setattr("bench.adapters.codex.platform.system", lambda: "Linux")
    elif failure == "missing":
        monkeypatch.setattr("bench.adapters.codex.shutil.which", lambda _name: None)
    else:
        monkeypatch.setattr("bench.adapters.codex.binary_digest", lambda _path: "0" * 64)
    executor = TestActualExecutor(Path("/synthetic-codex") if failure == "binary" else None)
    executor.docker_path = Path("/synthetic-docker")
    return executor


def assert_preflight_results(workspace: Workspace, state: WorkspaceState) -> None:
    assert all(attempt.process == "failed_to_start" for attempt in state.attempts)
    for attempt in state.attempts:
        artifact = next(
            row for row in state.artifacts if row.artifact_id == attempt.result_artifact_id
        )
        result = workspace.read_model(artifact.relative_path, AttemptResult)
        assert not result.capture.complete and not result.capture.terminal_observed
        assert result.capture.teardown_verified and result.capture.quiescence_verified
        assert result.runtime_inventory[0]["external_effects"] is False


@pytest.mark.parametrize("failure", ["platform", "missing", "binary"])
def test_actual_preflight_failure_consumes_launches_without_wedging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    workspace = create_workspace(tmp_path, ["patch-validation"], 1)
    plan_id = freeze_workspace(workspace)
    executor = preflight_failure(monkeypatch, failure)
    service = RunService(workspace, executor)
    state = service.run(workspace.read().version, plan_id)
    assert state.consumed_launches == 2 and len(state.attempts) == 2
    assert not state.pending and state.active_attempt_id is None
    assert_preflight_results(workspace, state)
    fresh = RunService(workspace, TestActualExecutor())
    assert fresh.recover(state.version) == state
    assert fresh.run(state.version, plan_id) == state


def test_actual_exception_after_root_creation_stays_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = create_workspace(tmp_path, ["patch-validation"], 1)
    plan_id = freeze_workspace(workspace)
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(TestActualExecutor, "_validate_context", lambda _self, _context: None)
    monkeypatch.setattr(
        TestActualExecutor, "_paths", lambda _self: (Path("/codex"), Path("/docker"), Path("/auth"))
    )

    def interrupted(root: Path) -> CaptureJournal:
        owner = next(tmp_path.glob("172x-bench-*/owner.json"))
        from bench.runtime.ownership import read_owned

        info = read_owned(owner)
        runtime = RuntimeRoot.__new__(RuntimeRoot)
        runtime.path, runtime.marker = root.parent, info
        runtime.inventory = read_owned(root.parent / "inventory.json")
        runtime.update(host_start_requested=True)
        raise OSError("synthetic failure after uncertain external-start intent")

    monkeypatch.setattr("bench.adapters.codex.CaptureJournal", interrupted)
    executor = TestActualExecutor(docker_path=Path("/synthetic-docker"))
    state = RunService(workspace, executor).run(workspace.read().version, plan_id)
    try:
        assert state.pending and state.active_attempt_id and state.consumed_launches == 1
        for _ in range(2):
            fresh = RunService(workspace, TestActualExecutor(docker_path=Path("/synthetic-docker")))
            state = fresh.recover(state.version)
            assert state.active_attempt_id and state.pending
            assert state.attempts[0].process == "termination_unknown"
    finally:
        for root in tmp_path.glob("172x-bench-*"):
            retire_private_tree(root)


@pytest.mark.parametrize("operation", ["recover", "cancel"])
def test_unjournaled_empty_runtime_never_becomes_verified_quiescence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    workspace = create_workspace(tmp_path, ["patch-validation"], 1)
    freeze_workspace(workspace)
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    service = RunService(workspace, TestActualExecutor(docker_path=Path("/synthetic-docker")))
    state = workspace.read()
    assert state.frozen_plan is not None
    state, context = service._reserve(
        state.version, state.frozen_plan.schedule[0], None, time.monotonic() + 60
    )
    if operation == "cancel":
        result = service.executor.cancel(context).result
    else:
        result = service.executor.recover(context).result
    assert result.process == "termination_unknown" and not result.capture.teardown_verified
    assert not result.capture.quiescence_verified and not result.runtime_inventory
    assert workspace.read() == state


class OwnedPrefixExecutor(TestActualExecutor):
    calls = 0
    roots: list[Path]

    def __init__(self) -> None:
        super().__init__(docker_path=Path("/synthetic-never-invoked-docker"))
        self.roots = []

    def execute(self, context: AttemptContext) -> ExecutionResult:
        self.calls += 1
        root = RuntimeRoot(context, self.profile.implementation_sha256)
        self.roots.append(root.path)
        root.update(host_closed=True)
        journal = CaptureJournal(root.path / "capture")
        journal.retain("provider_raw", b"  RAW_SENTINEL exact original bytes\n")
        execution = recover_owned(context, cast(Path, self.docker_path))
        return ExecutionResult(
            execution.result.model_copy(update={"origin": context.attempt.origin}),
            execution.artifacts,
        )

    def recover(self, _context: AttemptContext) -> ExecutionResult:
        raise AssertionError("Retirement recovery must not replay the executor or owned runtime.")


def paused_retirement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, point: str
) -> tuple[Workspace, OwnedPrefixExecutor, WorkspaceState]:
    workspace = create_workspace(tmp_path, ["patch-validation"], 1)
    plan_id = freeze_workspace(workspace)
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    executor = OwnedPrefixExecutor()
    original = executor.acknowledge_prepared

    def crash(context: AttemptContext, intent: JSONObject) -> None:
        durable = WorkspaceState.model_validate_json((workspace.path / "state.json").read_bytes())
        assert durable.pending[0].payload["operation"] == "post_seal_retirement"
        if point == "absent":
            original(context, intent)
        elif point == "partial":
            roots = intent["roots"]
            assert isinstance(roots, list)
            root = RetirementRoot.model_validate(roots[0])
            row = root.entries[0]
            (Path(root.path) / row[0]).unlink()
        elif point == "empty":
            roots = intent["roots"]
            assert isinstance(roots, list)
            root = RetirementRoot.model_validate(roots[0])
            root_fd = os.open(root.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                for row in root.entries[:-1]:
                    retirement_files._remove_entry(root_fd, row, root)
            finally:
                os.close(root_fd)
        raise OSError("synthetic post-seal interruption")

    monkeypatch.setattr(executor, "acknowledge_prepared", crash)
    with pytest.raises(StorageError, match="WORKSPACE_IO_FAILED"):
        RunService(workspace, executor).run(workspace.read().version, plan_id)
    return workspace, executor, workspace.read()


def sealed_bytes(workspace: Workspace, state: WorkspaceState) -> dict[str, bytes]:
    return {
        row.artifact_id: workspace.read_bytes(row.relative_path, 67108864)
        for row in state.artifacts
        if row.attempt_id == state.attempts[0].attempt_id
    }


@pytest.mark.parametrize("point", ["before", "partial", "empty", "absent"])
def test_fresh_retirement_recovery_preserves_sealed_result_and_exact_raw(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, point: str
) -> None:
    workspace, executor, state = paused_retirement(tmp_path, monkeypatch, point)
    before = sealed_bytes(workspace, state)
    assert state.consumed_launches == 1 and state.active_attempt_id is None and state.pending
    assert state.attempts[0].process == "interrupted" and state.attempts[0].result_artifact_id
    fresh = OwnedPrefixExecutor()
    service = RunService(workspace, fresh)
    recovered = service.recover(state.version)
    assert not recovered.pending and recovered.consumed_launches == 1 and fresh.calls == 0
    assert all(sealed_bytes(workspace, recovered)[key] == value for key, value in before.items())
    assert any(b"RAW_SENTINEL exact original bytes\n" in body for body in before.values())
    receipts = [row for row in recovered.artifacts if row.kind == "runtime_retirement"]
    assert len(receipts) == 1 and not executor.roots[0].exists()
    assert service.recover(recovered.version) == recovered


@pytest.mark.parametrize("written", [False, True])
def test_actual_deleted_root_receipt_crash_recreates_exact_reserved_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, written: bool
) -> None:
    workspace = create_workspace(tmp_path, ["patch-validation"], 1)
    plan_id = freeze_workspace(workspace)
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    executor = OwnedPrefixExecutor()
    original = WorkspaceTransaction.write_bytes

    def crash(transaction: WorkspaceTransaction, relative: str, data: bytes) -> FileIdentity:
        if b'"operation":"post_seal_capture_retirement"' in data:
            if written:
                original(transaction, relative, data)
            raise OSError("synthetic receipt publication interruption")
        return original(transaction, relative, data)

    monkeypatch.setattr(WorkspaceTransaction, "write_bytes", crash)
    with pytest.raises(StorageError, match="WORKSPACE_IO_FAILED"):
        RunService(workspace, executor).run(workspace.read().version, plan_id)
    monkeypatch.setattr(WorkspaceTransaction, "write_bytes", original)
    state = workspace.read()
    expected = state.pending[0].payload["post_seal"]
    assert isinstance(expected, dict) and isinstance(expected["artifact"], dict)
    receipt_id = expected["artifact"]["artifact_id"]
    before = sealed_bytes(workspace, state)
    assert not executor.roots[0].exists()
    recovered = RunService(workspace, OwnedPrefixExecutor()).recover(state.version)
    assert not recovered.pending and recovered.consumed_launches == 1
    receipt = next(row for row in recovered.artifacts if row.artifact_id == receipt_id)
    assert workspace.read_bytes(receipt.relative_path).hex() == expected["receipt_hex"]
    assert all(sealed_bytes(workspace, recovered)[key] == value for key, value in before.items())


@pytest.mark.parametrize(
    "drift", ["bytes", "replacement", "link", "hardlink", "fifo", "foreign", "gap"]
)
def test_retirement_drift_refuses_before_any_additional_deletion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, drift: str
) -> None:
    workspace, executor, state = paused_retirement(tmp_path, monkeypatch, "before")
    root = executor.roots[0]
    target = next((root / "capture").glob("*.raw"))
    outside = tmp_path / "original-sentinel"
    outside.write_bytes(b"ORIGINAL_FOREIGN_SENTINEL")
    if drift == "bytes":
        target.write_bytes(b"drift")
    elif drift == "replacement":
        data = target.read_bytes()
        target.unlink()
        target.write_bytes(data)
        target.chmod(0o600)
    elif drift in {"link", "hardlink", "fifo"}:
        target.unlink()
        if drift == "link":
            target.symlink_to(outside)
        elif drift == "hardlink":
            os.link(outside, target)
        else:
            os.mkfifo(target, 0o600)
    elif drift == "foreign":
        (root / "foreign").write_bytes(b"FOREIGN")
    else:
        (root / "owner.json").unlink()
    before = {str(path.relative_to(root)) for path in root.rglob("*")}
    with pytest.raises((BenchError, StorageError, OSError)):
        RunService(workspace, OwnedPrefixExecutor()).recover(state.version)
    assert {str(path.relative_to(root)) for path in root.rglob("*")} == before
    assert workspace.read() == state and outside.read_bytes() == b"ORIGINAL_FOREIGN_SENTINEL"


@pytest.mark.parametrize("committed", [False, True])
def test_result_publication_boundary_already_has_retirement_continuation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, committed: bool
) -> None:
    workspace = create_workspace(tmp_path, ["patch-validation"], 1)
    plan_id = freeze_workspace(workspace)
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    executor = OwnedPrefixExecutor()
    original = WorkspaceTransaction.commit

    def crash(transaction: WorkspaceTransaction, state: WorkspaceState) -> WorkspaceState:
        if state.pending and state.pending[0].payload.get("operation") == "post_seal_retirement":
            if committed:
                original(transaction, state)
            raise OSError("synthetic sealed-result publication interruption")
        return original(transaction, state)

    monkeypatch.setattr(WorkspaceTransaction, "commit", crash)
    with pytest.raises(StorageError, match="WORKSPACE_IO_FAILED"):
        RunService(workspace, executor).run(workspace.read().version, plan_id)
    monkeypatch.setattr(WorkspaceTransaction, "commit", original)
    state = workspace.read()
    assert state.pending and executor.roots[0].exists() and state.consumed_launches == 1
    reservation = workspace.path / "pending" / (state.pending[0].pending_id + ".json")
    original_reservation = reservation.read_bytes()
    assert b'"phase":"reserved"' in original_reservation
    assert b"post_seal_retirement" not in original_reservation
    recovered = RunService(workspace, OwnedPrefixExecutor()).recover(state.version)
    assert not recovered.pending and recovered.consumed_launches == 1
    assert not executor.roots[0].exists()
    assert len([row for row in recovered.artifacts if row.kind == "runtime_retirement"]) == 1
    assert reservation.read_bytes() == original_reservation


def test_replaced_runtime_root_is_preserved_and_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace, executor, state = paused_retirement(tmp_path, monkeypatch, "before")
    root = executor.roots[0]
    original = root.with_name(root.name + "-preserved-original")
    root.rename(original)
    root.mkdir(mode=0o700)
    sentinel = root / "foreign"
    sentinel.write_bytes(b"FOREIGN_ROOT_SENTINEL")
    sentinel.chmod(0o600)
    with pytest.raises(BenchError):
        RunService(workspace, OwnedPrefixExecutor()).recover(state.version)
    assert sentinel.read_bytes() == b"FOREIGN_ROOT_SENTINEL"
    assert original.exists() and workspace.read() == state


def test_compact_manifest_bound_fits_historical_60_slot_pending_headroom() -> None:
    rows: list[Entry] = []
    largest = (1 << 64) - 1
    for index in range(FRAME_COUNT_LIMIT):
        path = "recovery-" + "a" * 36 + "/" + f"{index:036d}.raw"
        rows.append((path, largest, largest, 384, largest, 56 * 1048576, "f" * 64))
    for index in range(PAYLOAD_LIMIT):
        path = "recovery-" + "a" * 36 + "/packed/" + f"{index:036d}.raw"
        rows.append((path, largest, largest, 384, largest, 56 * 1048576, "f" * 64))
    rows.append((".", largest, largest, 448, 0, 0, ""))
    root = RetirementRoot(path="/synthetic-root", owner={}, entries=rows)
    assert len(canonical_bytes(root)) < MANIFEST_BYTE_LIMIT
    # The complete prepared intent is explicitly bounded to1MiB; fixed receipt/control
    # metadata allowance32KiB remains below the old separately identified capacity gap.
    assert POST_SEAL_INTENT_ALLOWANCE < STATE_LIMIT - 7108745


def test_retirement_state_capacity_refuses_before_external_deletion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = create_workspace(tmp_path, ["patch-validation"], 1)
    plan_id = freeze_workspace(workspace)
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    state = workspace.read()
    padding = STATE_LIMIT - len(canonical_bytes(state)) - POST_SEAL_INTENT_ALLOWANCE // 2
    with workspace.mutation(state.version) as transaction:
        transaction.commit(
            state.model_copy(update={"receipts": [{"synthetic_padding": "p" * padding}]})
        )
    state = workspace.read()
    executor = OwnedPrefixExecutor()
    with pytest.raises(BenchError, match="ATTEMPT_STATE_CAPACITY_REFUSED"):
        RunService(workspace, executor).run(state.version, plan_id)
    assert executor.calls == 0 and not executor.roots and workspace.read() == state
