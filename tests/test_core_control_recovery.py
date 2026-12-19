"""Freeze and grading restore their exact durable payloads across publication prefixes."""

from pathlib import Path

import pytest
from core_support import SuccessfulExecutor, create_workspace, freeze_workspace, synthetic_profile

from bench.exceptions import StorageError
from bench.grading import GradingService
from bench.models import FileIdentity
from bench.planning import PlanningService
from bench.runner import RunService
from bench.workspace import WorkspaceTransaction


def _fail_publication(
    monkeypatch: pytest.MonkeyPatch, prefix: str, needle: bytes, written: bool
) -> None:
    original = WorkspaceTransaction.write_bytes

    def crash(transaction: WorkspaceTransaction, relative: str, data: bytes) -> FileIdentity:
        if relative.startswith(prefix) and needle in data:
            if written:
                original(transaction, relative, data)
            raise OSError("synthetic control publication interruption")
        return original(transaction, relative, data)

    monkeypatch.setattr(WorkspaceTransaction, "write_bytes", crash)


@pytest.mark.parametrize("written", [False, True])
def test_freeze_recovery_uses_original_exact_profile_and_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, written: bool
) -> None:
    workspace = create_workspace(tmp_path, ["patch-validation"], 1)
    original_profile = synthetic_profile()
    planner = PlanningService(workspace, original_profile)
    preview = planner.preview()
    with monkeypatch.context() as patch:
        _fail_publication(patch, "inputs/", b'"frozen_state_version"', written)
        with pytest.raises(StorageError, match="WORKSPACE_IO_FAILED"):
            planner.freeze(0, preview.plan_id)
    state = workspace.read()
    assert state.pending[0].kind == "freeze" and state.frozen_plan is None
    unavailable_profile = original_profile.model_copy(update={"admitted": False})
    recovered = PlanningService(workspace, unavailable_profile).recover(state.version)
    assert recovered.frozen_plan is not None and not recovered.pending
    assert recovered.frozen_plan.plan_id == preview.plan_id
    assert recovered.frozen_plan.profile == original_profile
    assert recovered.frozen_plan.frozen_state_version == recovered.version == 2


@pytest.mark.parametrize("written", [False, True])
def test_grade_recovery_publishes_only_original_durable_grade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, written: bool
) -> None:
    workspace = create_workspace(tmp_path, ["patch-validation"], 1)
    plan_id = freeze_workspace(workspace)
    state = RunService(workspace, SuccessfulExecutor()).run(workspace.read().version, plan_id)
    attempt = state.attempts[0]
    grader = GradingService(workspace)
    with monkeypatch.context() as patch:
        _fail_publication(patch, "grades/", b'"grade_id"', written)
        with pytest.raises(StorageError, match="WORKSPACE_IO_FAILED"):
            grader.grade(attempt.attempt_id, state.version)
    interrupted = workspace.read()
    pending = interrupted.pending[0]
    assert pending.kind == "grade" and not interrupted.grades
    recovered = grader.recover(interrupted.version)
    assert not recovered.pending and len(recovered.grades) == 1
    grade = recovered.grades[0]
    assert grade.model_dump(mode="json") == pending.payload["grade"]
    assert not grade.critical_failure and not grade.unknown
    assert grader.grade(attempt.attempt_id, recovered.version) == grade


def test_actual_profile_unknown_model_refuses_before_any_freeze_reservation(tmp_path: Path) -> None:
    from bench.exceptions import BenchError

    workspace = create_workspace(tmp_path, ["patch-validation"], 1)
    with workspace.mutation(0) as transaction:
        state = transaction.state
        transaction.commit(
            state.model_copy(
                update={"config": state.config.model_copy(update={"configured_model_id": "other"})}
            )
        )
    profile = synthetic_profile().model_copy(update={"lane": "actual"})
    planner = PlanningService(workspace, profile)
    before = workspace.read()
    with pytest.raises(BenchError, match="MODEL_CONTROL_UNSUPPORTED"):
        planner.freeze(before.version, planner.preview().plan_id)
    assert workspace.read() == before and not before.pending
