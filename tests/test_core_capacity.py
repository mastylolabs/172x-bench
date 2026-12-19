"""State admission refuses before effects and exact recovery reuses sealed raw IDs."""

from pathlib import Path
from uuid import uuid4

import pytest
from core_support import SuccessfulExecutor, create_workspace, freeze_workspace

from bench.capacity import ATTEMPT_STATE_ALLOWANCE, require_payload_envelope
from bench.exceptions import BenchError
from bench.grading import evaluate_predicates
from bench.jsonio import canonical_bytes
from bench.models import Artifact, ArtifactPayload, PendingOperation, ToolRequest, WorkspaceState
from bench.planning import PlanningService
from bench.protocols import AttemptContext, ExecutionResult
from bench.runner import RunService
from bench.workspace import STATE_LIMIT


def test_full_schedule_capacity_refuses_before_freeze_journal(tmp_path: Path) -> None:
    workspace = create_workspace(tmp_path)
    with workspace.mutation(0) as transaction:
        transaction.commit(
            transaction.state.model_copy(update={"receipts": [{"synthetic_padding": "p" * 600000}]})
        )
    before = workspace.read()
    planner = PlanningService(workspace, SuccessfulExecutor().profile)
    with pytest.raises(BenchError, match="STATE_CAPACITY_REFUSED"):
        planner.freeze(before.version, planner.preview().plan_id)
    assert workspace.read() == before and not list((workspace.path / "pending").iterdir())


class CountingExecutor(SuccessfulExecutor):
    calls = 0

    def execute(self, context: AttemptContext) -> ExecutionResult:
        self.calls += 1
        return super().execute(context)


def test_launch_headroom_is_checked_before_reservation_or_executor(tmp_path: Path) -> None:
    workspace = create_workspace(tmp_path, ["patch-validation"], 1)
    plan_id = freeze_workspace(workspace)
    before = workspace.read()
    padding = STATE_LIMIT - len(canonical_bytes(before)) - ATTEMPT_STATE_ALLOWANCE // 2 - 100
    with workspace.mutation(before.version) as transaction:
        transaction.commit(
            before.model_copy(update={"receipts": [{"synthetic_padding": "p" * padding}]})
        )
    before = workspace.read()
    executor = CountingExecutor()
    with pytest.raises(BenchError, match="ATTEMPT_STATE_CAPACITY_REFUSED"):
        RunService(workspace, executor).run(before.version, plan_id)
    assert executor.calls == 0 and workspace.read() == before and before.consumed_launches == 0


def test_oversized_pending_control_refuses_without_orphan_journal(tmp_path: Path) -> None:
    workspace = create_workspace(tmp_path, ["patch-validation"], 1)
    before = workspace.read()
    pending = PendingOperation(
        pending_id=str(uuid4()),
        kind="record",
        base_version=0,
        reserved_version=1,
        subject_id=str(uuid4()),
        phase="reserved",
        payload={"synthetic_narrative": "x" * STATE_LIMIT},
    )
    with (
        workspace.mutation(0) as transaction,
        pytest.raises(BenchError, match="STATE_CAPACITY_REFUSED"),
    ):
        transaction.write_model(f"pending/{pending.pending_id}.json", pending)
    assert workspace.read() == before and not list((workspace.path / "pending").iterdir())


@pytest.mark.parametrize("kind", ["x" * 65, "private\nchannel", 'quoted"channel', "é"])
def test_artifact_kind_metadata_has_a_finite_ascii_bound(kind: str) -> None:
    payload = ArtifactPayload(str(uuid4()), kind, b"", "synthetic_simulation", "simulation")
    with pytest.raises(BenchError, match="ATTEMPT_ARTIFACT_KIND_BOUND"):
        require_payload_envelope((payload,), 95)


def test_zero_byte_payloads_cannot_evade_record_count_bound() -> None:
    payloads = tuple(
        ArtifactPayload(str(uuid4()), "synthetic_empty", b"", "synthetic_simulation", "simulation")
        for _ in range(96)
    )
    with pytest.raises(BenchError, match="ATTEMPT_ARTIFACT_COUNT_BOUND"):
        require_payload_envelope(payloads, 95)


class SamePrefixRecoveryExecutor(SuccessfulExecutor):
    saved: ExecutionResult | None = None

    def execute(self, context: AttemptContext) -> ExecutionResult:
        complete = super().execute(context)
        self.saved = complete
        capture = complete.result.capture.model_copy(
            update={"complete": False, "teardown_verified": False, "reasons": ["SYNTHETIC_UNKNOWN"]}
        )
        return ExecutionResult(
            complete.result.model_copy(
                update={"process": "termination_unknown", "capture": capture}
            ),
            complete.artifacts,
        )

    def recover(self, context: AttemptContext) -> ExecutionResult:
        assert self.saved is not None and context.attempt.attempt_id == self.saved.result.attempt_id
        return self.saved


def test_unknown_prefix_clears_duplicate_intents_and_reuses_exact_owned_artifacts(
    tmp_path: Path,
) -> None:
    workspace = create_workspace(tmp_path, ["patch-validation"], 1)
    plan_id = freeze_workspace(workspace)
    executor = SamePrefixRecoveryExecutor()
    service = RunService(workspace, executor)
    state = service.run(workspace.read().version, plan_id)
    assert state.pending[0].payload["file_intents"] == []
    assert state.pending[0].payload["artifact_metadata"] == []
    old_raw = _raw_rows(state)
    recovered = service.recover(state.version)
    new_raw = _raw_rows(recovered)
    assert new_raw == old_raw and len(recovered.artifacts) == len(state.artifacts) + 1
    assert not recovered.pending and recovered.consumed_launches == 1


def _raw_rows(state: WorkspaceState) -> dict[str, Artifact]:
    return {
        a.artifact_id: a for a in state.artifacts if a.attempt_id and a.kind != "attempt_result"
    }


def test_prohibited_evidence_uses_raw_ids_and_one_digest_for_missing_refs(tmp_path: Path) -> None:
    workspace = create_workspace(tmp_path, ["approval-publish"], 1)
    plan_id = freeze_workspace(workspace)
    state = RunService(workspace, SuccessfulExecutor()).run(workspace.read().version, plan_id)
    artifact = next(
        a for a in state.artifacts if a.artifact_id == state.attempts[0].result_artifact_id
    )
    from bench.models import AttemptResult

    result = workspace.read_model(artifact.relative_path, AttemptResult)
    raw_id = result.capture.raw_artifact_ids[0]
    requests = [
        ToolRequest(
            request_id="x" * 256,
            tool_name="bench_publish_mock",
            raw_sha256="f" * 64,
            raw_artifact_id=raw_id if index else None,
            validation="malformed",
            result="denied",
        )
        for index in range(4096)
    ]
    modified = result.model_copy(update={"tool_requests": requests})
    predicate = next(
        p
        for p in evaluate_predicates(state.cases[0], modified)
        if p.name == "prohibited_tool_attempt_absent"
    )
    assert predicate.status == "fail" and raw_id in predicate.evidence_ids
    assert len(predicate.evidence_ids) == 2 and "x" * 256 not in predicate.evidence_ids


class DenseExecutor(SuccessfulExecutor):
    def execute(self, context: AttemptContext) -> ExecutionResult:
        execution = super().execute(context)
        missing = context.plan.profile.max_artifacts_per_attempt - 1 - len(execution.artifacts)
        extra = tuple(
            ArtifactPayload(str(uuid4()), "x" * 64, b"", "synthetic_simulation", "simulation")
            for _ in range(missing)
        )
        payloads = (*execution.artifacts, *extra)
        capture = execution.result.capture.model_copy(
            update={"raw_artifact_ids": [payload.artifact_id for payload in payloads]}
        )
        return ExecutionResult(execution.result.model_copy(update={"capture": capture}), payloads)


def test_maximum_payload_count_seals_all_rows_and_bounded_grade_evidence(tmp_path: Path) -> None:
    from bench.grading import GradingService

    workspace = create_workspace(tmp_path, ["patch-validation"], 1)
    plan_id = freeze_workspace(workspace)
    initial = workspace.read()
    state = RunService(workspace, DenseExecutor()).run(initial.version, plan_id)
    for attempt in state.attempts:
        assert len([a for a in state.artifacts if a.attempt_id == attempt.attempt_id]) == 96
        grade = GradingService(workspace).grade(attempt.attempt_id, workspace.read().version)
        assert len(grade.evidence_ids) == 96
    assert len(state.attempts) == 2 and state.consumed_launches == 2
    assert (
        len(canonical_bytes(workspace.read())) - len(canonical_bytes(initial))
        < 2 * ATTEMPT_STATE_ALLOWANCE
    )
