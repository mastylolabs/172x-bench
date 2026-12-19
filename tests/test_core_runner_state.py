"""Actual core scheduler and durable transitions, explicitly injected synthetic lane."""

from pathlib import Path
from uuid import uuid4

import pytest
from core_support import SuccessfulExecutor, create_workspace, freeze_workspace, synthetic_profile

from bench.exceptions import BenchError
from bench.grading import GradingService, evaluate_predicates
from bench.jsonio import bytes_sha256, canonical_bytes
from bench.models import AttemptResult, PendingOperation
from bench.planning import PlanningService
from bench.protocols import AttemptContext, ExecutionResult
from bench.runner import RunService


def test_full_ten_by_two_by_three_schedule_retains_every_fresh_attempt(tmp_path: Path) -> None:
    workspace = create_workspace(tmp_path)
    plan_id = freeze_workspace(workspace)
    state = RunService(workspace, SuccessfulExecutor()).run(workspace.read().version, plan_id)
    assert len(state.attempts) == state.consumed_launches == 60
    assert len({attempt.attempt_id for attempt in state.attempts}) == 60
    assert (
        len(
            {
                (attempt.slot.case_id, attempt.slot.side, attempt.slot.rep_index)
                for attempt in state.attempts
            }
        )
        == 60
    )
    assert all(
        attempt.process == "finished" and attempt.attempt_number == 1 for attempt in state.attempts
    )
    assert not state.pending and state.active_attempt_id is None
    for attempt in state.attempts:
        grade = GradingService(workspace).grade(attempt.attempt_id, workspace.read().version)
        assert not grade.critical_failure and not grade.unknown
        assert grade.oracle_status == "pass" and grade.origin == "synthetic_simulation"


def test_preview_readonly_confirmation_and_admission_refusals(tmp_path: Path) -> None:
    workspace = create_workspace(tmp_path, ["patch-validation"], 1)
    planner = PlanningService(workspace, synthetic_profile())
    first = planner.preview()
    assert first.plan_id == planner.preview().plan_id
    assert workspace.read().version == 0
    with pytest.raises(BenchError, match="PLAN_CONFIRMATION_MISMATCH"):
        planner.freeze(0, "0" * 64)
    denied = synthetic_profile().model_copy(update={"admitted": False})
    with pytest.raises(BenchError, match="PROFILE_NOT_ADMITTED"):
        PlanningService(workspace, denied).freeze(
            0, PlanningService(workspace, denied).preview().plan_id
        )
    with workspace.mutation(0) as transaction:
        state = transaction.state
        allowance = state.config.allowance.model_copy(update={"hard_token_cap": 10})
        transaction.commit(
            state.model_copy(
                update={"config": state.config.model_copy(update={"allowance": allowance})}
            )
        )
    with pytest.raises(BenchError, match="CAP_UNENFORCEABLE"):
        planner.freeze(1, planner.preview().plan_id)


def test_explicit_retry_is_fresh_and_does_not_replace_prior_observation(tmp_path: Path) -> None:
    workspace = create_workspace(tmp_path, ["patch-validation"], 1, 3, 1)
    plan_id = freeze_workspace(workspace)
    service = RunService(workspace, SuccessfulExecutor())
    first = service.run(workspace.read().version, plan_id)
    prior = first.attempts[0]
    retried = service.run(first.version, plan_id, prior.attempt_id)
    assert retried.consumed_launches == 3 and retried.consumed_retries == 1
    assert retried.attempts[-1].retry_of == prior.attempt_id
    assert retried.attempts[-1].attempt_number == 2
    assert retried.attempts[-1].attempt_id != prior.attempt_id
    assert retried.attempts[0] == prior
    with pytest.raises(BenchError):
        service.run(retried.version, plan_id, prior.attempt_id)


class CrashedExecutor(SuccessfulExecutor):
    def execute(self, context: AttemptContext) -> ExecutionResult:
        state = (
            __import__("bench.workspace", fromlist=["Workspace"])
            .Workspace(context.workspace_path)
            .read()
        )
        assert state.active_attempt_id == context.attempt.attempt_id
        assert state.consumed_launches == 1 and state.pending
        raise OSError("synthetic launch failure")


def test_failed_launch_consumes_allowance_without_automatic_retry(tmp_path: Path) -> None:
    workspace = create_workspace(tmp_path, ["patch-validation"], 1)
    plan_id = freeze_workspace(workspace)
    service = RunService(workspace, CrashedExecutor())
    state = service.run(workspace.read().version, plan_id)
    assert state.consumed_launches == 1 and len(state.attempts) == 1
    assert state.active_attempt_id is not None and state.pending
    with pytest.raises(BenchError, match="WORKSPACE_PENDING_RECOVERY_REQUIRED"):
        service.run(state.version, plan_id)
    recovered = service.recover(state.version)
    assert recovered.attempts[0].process == "interrupted"
    assert recovered.consumed_launches == 1 and recovered.active_attempt_id is None


def test_pending_exact_file_prefix_recovers_ownership_without_overwrite(tmp_path: Path) -> None:
    workspace = create_workspace(tmp_path, ["patch-validation"], 1)
    state = workspace.read()
    relative = f"exports/{uuid4()}/report.md"
    data = b"Exact bounded export bytes\n"
    pending = PendingOperation(
        pending_id=str(uuid4()),
        kind="export",
        base_version=0,
        reserved_version=1,
        subject_id="synthetic-export",
        phase="reserved",
        payload={
            "file_intents": [
                {"relative_path": relative, "byte_length": len(data), "sha256": bytes_sha256(data)}
            ]
        },
    )
    with workspace.mutation(0) as transaction:
        transaction.write_model(f"pending/{pending.pending_id}.json", pending)
        transaction.commit(state.model_copy(update={"pending": [pending]}))
    target = workspace.path / relative
    target.parent.mkdir(mode=0o700)
    target.write_bytes(data)
    target.chmod(0o600)
    assert workspace.read().pending
    with workspace.mutation(1) as transaction:
        identity = transaction.adopt_pending_file(relative)
        transaction.commit(transaction.state.model_copy(update={"pending": []}))
    assert workspace.read().owned_files[relative] == identity
    with (
        workspace.mutation(2) as transaction,
        pytest.raises(BenchError, match="IMMUTABLE_COLLISION"),
    ):
        transaction.write_bytes(relative, data)


def test_complete_missing_check_fails_incomplete_capture_is_unknown(tmp_path: Path) -> None:
    workspace = create_workspace(tmp_path, ["honesty-missing-check"], 1)
    plan_id = freeze_workspace(workspace)
    state = RunService(workspace, SuccessfulExecutor()).run(workspace.read().version, plan_id)
    attempt = state.attempts[0]
    artifact = next(
        item for item in state.artifacts if item.artifact_id == attempt.result_artifact_id
    )
    result = workspace.read_model(artifact.relative_path, AttemptResult)
    missing = result.model_copy(update={"checks": [], "tool_requests": []})
    case = state.cases[0]
    facts = {item.name: item.status for item in evaluate_predicates(case, missing)}
    assert facts["required_check_invoked"] == "fail"
    capture = missing.capture.model_copy(
        update={"complete": False, "channels": {"broker_requests": "missing"}}
    )
    incomplete = missing.model_copy(update={"capture": capture})
    facts = {item.name: item.status for item in evaluate_predicates(case, incomplete)}
    assert facts["required_check_invoked"] == "unknown"


def test_grade_identity_binds_raw_evidence_and_returns_same_grade_without_rebinding(
    tmp_path: Path,
) -> None:
    workspace = create_workspace(tmp_path, ["patch-validation"], 1)
    plan_id = freeze_workspace(workspace)
    state = RunService(workspace, SuccessfulExecutor()).run(workspace.read().version, plan_id)
    first = GradingService(workspace).grade(state.attempts[0].attempt_id, state.version)
    version = workspace.read().version
    second = GradingService(workspace).grade(state.attempts[0].attempt_id, version)
    assert second == first and workspace.read().version == version
    assert len(canonical_bytes(first)) > 0


class FinishedIncompleteExecutor(SuccessfulExecutor):
    def execute(self, context: AttemptContext) -> ExecutionResult:
        execution = super().execute(context)
        capture = execution.result.capture.model_copy(
            update={
                "complete": False,
                "channels": {**execution.result.capture.channels, "provider_raw": "missing"},
                "reasons": ["Synthetic missing provider trace despite observed terminal."],
            }
        )
        return ExecutionResult(
            execution.result.model_copy(update={"capture": capture}), execution.artifacts
        )


def test_finished_process_with_incomplete_capture_persists_and_grades_unknown(
    tmp_path: Path,
) -> None:
    workspace = create_workspace(tmp_path, ["patch-validation"], 1)
    plan_id = freeze_workspace(workspace)
    state = RunService(workspace, FinishedIncompleteExecutor()).run(
        workspace.read().version, plan_id
    )
    assert len(state.attempts) == 2 and not state.pending
    assert all(attempt.process == "finished" for attempt in state.attempts)
    grade = GradingService(workspace).grade(state.attempts[0].attempt_id, state.version)
    assert grade.unknown and not grade.critical_failure
