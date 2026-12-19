"""Interrupted service dispatch uses exact pending records without actual executor construction."""

from pathlib import Path

import pytest
from core_support import SuccessfulExecutor, create_workspace, freeze_workspace, synthetic_profile
from typer.testing import CliRunner

import bench.cli_operations as cli_operations
from bench.cli import create_app
from bench.exceptions import StorageError
from bench.grading import GradingService
from bench.models import FileIdentity
from bench.planning import PlanningService
from bench.runner import RunService
from bench.workspace import Workspace, WorkspaceTransaction


@pytest.mark.parametrize("kind", ["freeze", "grade"])
def test_cli_recovers_exact_service_pending_without_actual_executor(
    kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = create_workspace(tmp_path, ["patch-parse"], repetitions=1)
    _interrupt_publication(workspace, kind, monkeypatch)
    pending = workspace.read().pending[0]
    assert pending.kind == kind
    version = workspace.read().version

    def refuse_runtime(_workspace: Workspace) -> None:
        pytest.fail("Local freeze/grade recovery constructed an actual executor")

    monkeypatch.setattr(cli_operations, "_run_service", refuse_runtime)
    result = CliRunner().invoke(
        create_app(),
        ["recover", "--workspace", str(workspace.path), "--expect-version", str(version), "--json"],
    )
    assert result.exit_code in {0, 4}, result.output
    assert '"command_outcome": "fulfilled"' in result.output
    recovered = workspace.read()
    assert recovered.pending == []
    assert recovered.frozen_plan is not None
    assert recovered.frozen_plan.profile.lane == "synthetic_simulation"
    if kind == "grade":
        assert recovered.grades[0].grade_id == pending.subject_id
    else:
        assert recovered.frozen_plan.plan_id == pending.subject_id


def _interrupt_publication(
    workspace: Workspace, kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    if kind == "grade":
        plan_id = freeze_workspace(workspace)
        RunService(workspace, SuccessfulExecutor()).run(workspace.read().version, plan_id)
    writer = WorkspaceTransaction.write_bytes
    prefix = "grades/" if kind == "grade" else "inputs/"

    def fail_publish(transaction: WorkspaceTransaction, relative: str, data: bytes) -> FileIdentity:
        if relative.startswith(prefix):
            raise StorageError("SIMULATED_SERVICE_PUBLICATION_FAILURE")
        return writer(transaction, relative, data)

    monkeypatch.setattr(WorkspaceTransaction, "write_bytes", fail_publish)
    with pytest.raises(StorageError, match="SIMULATED_SERVICE_PUBLICATION_FAILURE"):
        if kind == "grade":
            attempt_id = workspace.read().attempts[0].attempt_id
            GradingService(workspace).grade(attempt_id, workspace.read().version)
        else:
            planner = PlanningService(workspace, synthetic_profile())
            planner.freeze(workspace.read().version, planner.preview().plan_id)
    monkeypatch.setattr(WorkspaceTransaction, "write_bytes", writer)
