"""Retirement receipts preserve sealed results across their own publication crashes."""

from pathlib import Path
from uuid import uuid4

import pytest
from core_support import SuccessfulExecutor, create_workspace, freeze_workspace

from bench.exceptions import StorageError
from bench.models import ArtifactPayload, FileIdentity
from bench.protocols import AttemptContext, ExecutionResult
from bench.runner import RunService
from bench.workspace import WorkspaceTransaction


class ReceiptExecutor(SuccessfulExecutor):
    calls = 0

    def acknowledge_sealed(
        self, context: AttemptContext, execution: ExecutionResult
    ) -> tuple[ArtifactPayload, ...]:
        assert execution.result.attempt_id == context.attempt.attempt_id
        self.calls += 1
        return (
            ArtifactPayload(
                str(uuid4()),
                "runtime_retirement",
                b'{"synthetic_retirement":true}',
                "synthetic_simulation",
                "simulation",
            ),
        )


def test_post_seal_receipts_have_owned_immutable_artifacts(tmp_path: Path) -> None:
    workspace = create_workspace(tmp_path, ["patch-validation"], 1)
    plan_id = freeze_workspace(workspace)
    executor = ReceiptExecutor()
    state = RunService(workspace, executor).run(workspace.read().version, plan_id)
    assert executor.calls == 2 and len(state.attempts) == state.consumed_launches == 2
    receipts = [artifact for artifact in state.artifacts if artifact.kind == "runtime_retirement"]
    assert len(receipts) == 2 and not state.pending
    assert all(artifact.relative_path in state.owned_files for artifact in receipts)


@pytest.mark.parametrize("written", [False, True])
def test_receipt_crash_preserves_result_and_recovers_only_complete_exact_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, written: bool
) -> None:
    workspace = create_workspace(tmp_path, ["patch-validation"], 1)
    plan_id = freeze_workspace(workspace)
    executor = ReceiptExecutor()
    service = RunService(workspace, executor)
    original = WorkspaceTransaction.write_bytes

    def crash(transaction: WorkspaceTransaction, relative: str, data: bytes) -> FileIdentity:
        if data == b'{"synthetic_retirement":true}':
            if written:
                original(transaction, relative, data)
            raise OSError("synthetic receipt publication interruption")
        return original(transaction, relative, data)

    monkeypatch.setattr(WorkspaceTransaction, "write_bytes", crash)
    with pytest.raises(StorageError, match="WORKSPACE_IO_FAILED"):
        service.run(workspace.read().version, plan_id)
    monkeypatch.setattr(WorkspaceTransaction, "write_bytes", original)
    state = workspace.read()
    assert state.attempts[0].process == "finished" and state.attempts[0].result_artifact_id
    assert state.consumed_launches == 1 and state.active_attempt_id is None
    pending = state.pending[0]
    assert pending.payload["operation"] == "post_seal_receipts"
    if written:
        recovered = service.recover(state.version)
        assert not recovered.pending and recovered.consumed_launches == 1
        assert any(item.kind == "runtime_retirement" for item in recovered.artifacts)
    else:
        with pytest.raises(StorageError, match="PENDING_RECEIPT_INCOMPLETE") as error:
            service.recover(state.version)
        assert error.value.object_id == pending.pending_id
        assert workspace.read() == state


class FailedReceiptExecutor(ReceiptExecutor):
    def execute(self, _context: AttemptContext) -> ExecutionResult:
        raise OSError("synthetic failed launch")


def test_unknown_teardown_never_acknowledges_retirement(tmp_path: Path) -> None:
    workspace = create_workspace(tmp_path, ["patch-validation"], 1)
    plan_id = freeze_workspace(workspace)
    executor = FailedReceiptExecutor()
    state = RunService(workspace, executor).run(workspace.read().version, plan_id)
    assert state.pending and state.active_attempt_id and executor.calls == 0
