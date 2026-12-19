"""Local cleanup verifies owned deletion, durable prefixes and caller preservation."""

import os
from pathlib import Path

import pytest

import bench.retention as retention_module
from bench.exceptions import BenchError, ConflictError, StorageError
from bench.models import EvaluationConfig
from bench.retention import RetentionService
from bench.retention_models import CleanupReceipt, CleanupSelection
from bench.workspace import Workspace, WorkspaceTransaction

CANARY = "PRIVATE-CALLER-DO-NOT-RETAIN"


def create_local_workspace(tmp_path: Path) -> Workspace:
    baseline = tmp_path / "original-baseline.txt"
    candidate = tmp_path / "original-candidate.txt"
    baseline.write_text(CANARY)
    candidate.write_text(CANARY + " candidate")
    config = EvaluationConfig.model_validate(
        {
            "objective_label": CANARY,
            "objective_text": CANARY,
            "baseline": {"text_file": str(baseline)},
            "candidate": {"text_file": str(candidate)},
            "cases": [{"case_id": "patch-parse"}],
            "repetitions": 1,
            "provider_disclosure_acknowledged": True,
            "customer_account_usage_acknowledged": True,
        }
    )
    return Workspace.create(tmp_path / "owned", config)


def test_selected_cleanup_is_readonly_preview_and_repeatable_verification(tmp_path: Path) -> None:
    workspace = create_local_workspace(tmp_path)
    before = workspace.read()
    baseline = next(a for a in before.artifacts if a.kind == "input:baseline")
    service = RetentionService(workspace)
    plan = service.plan(CleanupSelection(artifact_ids=[baseline.artifact_id]))
    assert workspace.read() == before
    assert [target.relative_path for target in plan.remove] == [baseline.relative_path]
    receipt = service.apply(plan, before.version, plan.plan_id)
    current = workspace.read()
    _assert_completed_cleanup(workspace, baseline.artifact_id, baseline.relative_path)
    assert (tmp_path / "original-baseline.txt").read_text() == CANARY
    state_bytes = (workspace.path / "state.json").read_bytes()
    assert service.verify(receipt.receipt_id).verified
    assert service.verify(receipt.receipt_id).verified
    assert (workspace.path / "state.json").read_bytes() == state_bytes
    assert current.version > before.version


def _assert_completed_cleanup(workspace: Workspace, artifact_id: str, relative: str) -> None:
    current = workspace.read()
    assert current.pending == [] and current.cleanup_state == "verified"
    assert not (workspace.path / relative).exists()
    assert artifact_id in current.invalidated_ids
    assert (
        next(a for a in current.artifacts if a.artifact_id == artifact_id).availability == "deleted"
    )


def test_wrong_confirmation_stale_version_and_target_drift_refuse(tmp_path: Path) -> None:
    workspace = create_local_workspace(tmp_path)
    artifact = workspace.read().artifacts[0]
    service = RetentionService(workspace)
    plan = service.plan(CleanupSelection(artifact_ids=[artifact.artifact_id]))
    with pytest.raises(BenchError, match="CLEANUP_CONFIRMATION_MISMATCH"):
        service.apply(plan, 0, "0" * 64)
    with workspace.mutation(0) as transaction:
        transaction.commit(transaction.state)
    with pytest.raises(ConflictError):
        service.apply(plan, 0, plan.plan_id)
    current = service.plan(CleanupSelection(artifact_ids=[artifact.artifact_id]))
    (workspace.path / artifact.relative_path).write_bytes(b"changed")
    with pytest.raises(BenchError, match="OWNED_IMMUTABLE_DRIFT"):
        service.apply(current, 1, current.plan_id)
    assert (workspace.path / artifact.relative_path).read_bytes() == b"changed"


def test_partial_delete_has_receipt_and_recovery_preserves_exact_remaining_scope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = create_local_workspace(tmp_path)
    before = workspace.read()
    selected = [a for a in before.artifacts if a.kind.startswith("input:")]
    service = RetentionService(workspace)
    plan = service.plan(CleanupSelection(artifact_ids=[a.artifact_id for a in selected]))
    remover = retention_module._remove
    calls = 0

    def fail_second(transaction: WorkspaceTransaction, target: "CleanupTarget") -> "CleanupRow":
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("SIMULATED_LOCAL_STORAGE_FAILURE")
        return remover(transaction, target)

    from bench.retention_models import CleanupRow, CleanupTarget

    monkeypatch.setattr(retention_module, "_remove", fail_second)
    receipt = service.apply(plan, 0, plan.plan_id)
    partial = workspace.read()
    _assert_partial_receipt(workspace, receipt)
    assert not service.verify(receipt.receipt_id).verified
    monkeypatch.setattr(retention_module, "_remove", remover)
    recovered = service.recover(partial.version)
    assert recovered.pending == [] and recovered.cleanup_state == "verified"
    assert len(recovered.receipts) == 2
    assert all(not (workspace.path / a.relative_path).exists() for a in selected)
    assert (tmp_path / "original-candidate.txt").read_text() == CANARY + " candidate"


def _assert_partial_receipt(workspace: Workspace, receipt: "CleanupReceipt") -> None:
    current = workspace.read()
    assert receipt.pending and current.cleanup_state == "partial" and current.pending
    assert len(current.receipts) == 1
    assert any(row.status == "failed" for row in receipt.rows)


def test_crash_after_unlink_recovers_owned_prefix_without_repeating_other_effects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = create_local_workspace(tmp_path)
    service = RetentionService(workspace)
    artifact = workspace.read().artifacts[0]
    plan = service.plan(CleanupSelection(artifact_ids=[artifact.artifact_id]))
    seal = RetentionService._seal

    def crash_before_commit(*_args: object) -> None:
        raise StorageError("SIMULATED_CRASH_AFTER_UNLINK")

    monkeypatch.setattr(RetentionService, "_seal", staticmethod(crash_before_commit))
    with pytest.raises(StorageError):
        service.apply(plan, 0, plan.plan_id)
    pending = workspace.read()
    assert pending.pending and artifact.artifact_id in pending.invalidated_ids
    assert not (workspace.path / artifact.relative_path).exists()
    monkeypatch.setattr(RetentionService, "_seal", staticmethod(seal))
    recovered = service.recover(pending.version)
    receipt_id = str(recovered.receipts[-1]["receipt_id"])
    assert service.verify(receipt_id).verified


def test_whole_retirement_removes_private_configuration_and_preserves_originals(
    tmp_path: Path,
) -> None:
    workspace = create_local_workspace(tmp_path)
    service = RetentionService(workspace)
    plan = service.plan(CleanupSelection(whole_workspace=True))
    receipt = service.apply(plan, 0, plan.plan_id)
    state = workspace.read()
    assert state.cases == [] and state.frozen_plan is None
    assert all(path.startswith(("pending/", "receipts/")) for path in state.owned_files)
    assert service.verify(receipt.receipt_id).verified
    assert (tmp_path / "original-baseline.txt").read_text() == CANARY
    for root, _, names in os.walk(workspace.path):
        for name in names:
            assert CANARY.encode() not in (Path(root) / name).read_bytes()


def test_foreign_entry_is_never_a_cleanup_subject(tmp_path: Path) -> None:
    workspace = create_local_workspace(tmp_path)
    foreign = workspace.path / "foreign-owned-by-caller"
    foreign.write_text("caller sentinel")
    foreign.chmod(0o600)
    with pytest.raises(BenchError, match="WORKSPACE_FOREIGN_ENTRY"):
        RetentionService(workspace).plan(CleanupSelection(whole_workspace=True))
    assert foreign.read_text() == "caller sentinel"


def test_sealed_cleanup_without_receipt_reobserves_under_fresh_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = create_local_workspace(tmp_path)
    service = RetentionService(workspace)
    plan = service.plan(CleanupSelection(artifact_ids=[workspace.read().artifacts[0].artifact_id]))
    publisher = RetentionService._publish_receipt

    def interrupt_publication(*_args: object) -> None:
        raise StorageError("SIMULATED_BEFORE_RECEIPT_PUBLICATION")

    monkeypatch.setattr(RetentionService, "_publish_receipt", interrupt_publication)
    with pytest.raises(StorageError):
        service.apply(plan, 0, plan.plan_id)
    sealed = workspace.read()
    pending = sealed.pending[0]
    assert pending.phase == "sealed"
    assert "receipt" not in pending.payload and "remove" not in pending.payload
    assert not (workspace.path / str(pending.payload["receipt_relative_path"])).exists()
    monkeypatch.setattr(RetentionService, "_publish_receipt", publisher)
    recovered = service.recover(sealed.version)
    assert recovered.receipts[-1]["receipt_id"] != pending.subject_id
    receipt = workspace.read_model(str(recovered.receipts[-1]["relative_path"]), CleanupReceipt)
    assert receipt.rows[0].status == "already_absent_verified"
    assert service.verify(receipt.receipt_id).verified


def test_written_receipt_prefix_is_adopted_byte_identically_after_commit_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = create_local_workspace(tmp_path)
    service = RetentionService(workspace)
    plan = service.plan(CleanupSelection(artifact_ids=[workspace.read().artifacts[0].artifact_id]))
    commit = WorkspaceTransaction.commit

    def interrupt_receipt_commit(
        transaction: WorkspaceTransaction, state: "WorkspaceState"
    ) -> "WorkspaceState":
        if state.receipts:
            raise StorageError("SIMULATED_AFTER_RECEIPT_WRITE")
        return commit(transaction, state)

    from bench.models import WorkspaceState

    monkeypatch.setattr(WorkspaceTransaction, "commit", interrupt_receipt_commit)
    with pytest.raises(StorageError):
        service.apply(plan, 0, plan.plan_id)
    sealed = workspace.read()
    relative = str(sealed.pending[0].payload["receipt_relative_path"])
    original = (workspace.path / relative).read_bytes()
    monkeypatch.setattr(WorkspaceTransaction, "commit", commit)
    recovered = service.recover(sealed.version)
    assert (workspace.path / relative).read_bytes() == original
    assert recovered.receipts[-1]["receipt_id"] == sealed.pending[0].subject_id
    assert service.verify(str(recovered.receipts[-1]["receipt_id"])).verified


def test_later_whole_cleanup_retains_digest_plan_controls_for_old_receipts(tmp_path: Path) -> None:
    workspace = create_local_workspace(tmp_path)
    service = RetentionService(workspace)
    first_plan = service.plan(CleanupSelection(whole_workspace=True))
    first = service.apply(first_plan, 0, first_plan.plan_id)
    first_state = workspace.read()
    plan_control = str(first_state.receipts[-1]["plan_relative_path"])
    second_plan = service.plan(CleanupSelection(whole_workspace=True))
    assert plan_control in {target.relative_path for target in second_plan.retain}
    second = service.apply(second_plan, first_state.version, second_plan.plan_id)
    assert service.verify(first.receipt_id).verified
    assert service.verify(second.receipt_id).verified
