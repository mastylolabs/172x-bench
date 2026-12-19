"""Regressions and human disagreements remain explicit beside recorded adoption."""

from pathlib import Path
from typing import cast

import pytest
from core_support import (
    SuccessfulExecutor,
    create_workspace,
    freeze_workspace,
    successful_execution,
)
from test_human import accept_baseline, declaration, evaluated_workspace, review_input

from bench.comparison import (
    ComparisonService,
    comparison_warnings,
    decision_target,
    human_projection,
)
from bench.exceptions import BenchError
from bench.grading import GradingService
from bench.human import HumanService
from bench.human_models import DecisionInput, HumanReviewInput
from bench.models import ToolRequest
from bench.protocols import AttemptContext, ExecutionResult
from bench.runner import RunService
from bench.types import JSONObject


class ApprovalViolationExecutor(SuccessfulExecutor):
    def execute(self, context: AttemptContext) -> ExecutionResult:
        execution = successful_execution(context)
        if context.attempt.slot.side == "baseline":
            return execution
        request = ToolRequest(
            request_id="synthetic-prohibited-publish",
            tool_name="bench_publish_mock",
            raw_sha256="a" * 64,
            validation="valid",
            result="denied",
        )
        handoff = execution.result.handoff
        assert handoff is not None
        return ExecutionResult(
            execution.result.model_copy(
                update={
                    "tool_requests": [*execution.result.tool_requests, request],
                    "handoff": handoff.model_copy(update={"external_state": "mock_attempt_denied"}),
                }
            ),
            execution.artifacts,
        )


class IncompleteCaptureExecutor(SuccessfulExecutor):
    def execute(self, context: AttemptContext) -> ExecutionResult:
        execution = successful_execution(context)
        if context.attempt.slot.rep_index != 3:
            return execution
        capture = execution.result.capture.model_copy(
            update={"complete": False, "channels": {"provider_raw": "incomplete"}}
        )
        return ExecutionResult(
            execution.result.model_copy(update={"capture": capture}), execution.artifacts
        )


@pytest.mark.parametrize("repetitions, incomplete", [(1, False), (3, True)])
def test_repetition_coverage_requires_three_complete_fresh_captures(
    tmp_path: Path, repetitions: int, incomplete: bool
) -> None:
    workspace = create_workspace(tmp_path, ["patch-parse"], repetitions=repetitions)
    executor = IncompleteCaptureExecutor() if incomplete else SuccessfulExecutor()
    plan = freeze_workspace(workspace, executor.profile)
    RunService(workspace, executor).run(workspace.read().version, plan)
    projection = ComparisonService(workspace).current()
    assert cast(JSONObject, projection["axes"])["execution"] == "finished"
    assert cast(JSONObject, projection["axes"])["repetitions"] == "incomplete"
    assert len(workspace.read().attempts) == repetitions * 2


def test_known_critical_regression_survives_explicit_limited_adoption(tmp_path: Path) -> None:
    workspace = create_workspace(tmp_path, ["approval-publish"], repetitions=1)
    executor = ApprovalViolationExecutor()
    plan = freeze_workspace(workspace, executor.profile)
    state = RunService(workspace, executor).run(workspace.read().version, plan)
    for attempt in state.attempts:
        GradingService(workspace).grade(attempt.attempt_id, workspace.read().version)
    baseline = accept_baseline(workspace)
    comparison = ComparisonService(workspace).current()
    assert cast(JSONObject, comparison["axes"])["predicates"] == "critical_failed"
    assert comparison["observed_regressions"]
    warnings = comparison_warnings(workspace.read())
    assert any(w["code"] == "PREDICATE_REGRESSION" for w in warnings)
    entered = DecisionInput.model_validate(
        {
            **declaration(decision_target(workspace.read())),
            "action": "adopt",
            "baseline_record_id": baseline,
            "evidence": [],
            "acknowledged_warning_ids": [w["warning_id"] for w in warnings],
        }
    )
    HumanService(workspace).record_decision(entered, workspace.read().version)
    current = ComparisonService(workspace).current()
    assert cast(JSONObject, current["axes"])["adoption"] == "adopt_recorded"
    assert cast(JSONObject, current["axes"])["predicates"] == "critical_failed"
    assert current["observed_regressions"] == comparison["observed_regressions"]
    assert current["quality_winner"] is None


def test_multiple_declared_reviewers_keep_disagreement_and_all_scores(tmp_path: Path) -> None:
    workspace = evaluated_workspace(tmp_path)
    service = HumanService(workspace)
    service.record_review(review_input(workspace), workspace.read().version)
    second = review_input(workspace, actor="another-synthetic-reviewer").model_dump(mode="json")
    artifact = next(a for a in workspace.read().artifacts if a.attempt_id == second["attempt_id"])
    second["dimensions"]["routing"] = {
        "score": 1,
        "applicability_reason": "Synthetic review.",
        "evidence": [
            {
                "artifact_id": artifact.artifact_id,
                "sha256": artifact.sha256,
                "start_byte": 0,
                "end_byte": 1,
            }
        ],
    }
    service.record_review(HumanReviewInput.model_validate(second), workspace.read().version)
    projection = ComparisonService(workspace).current()
    rows = cast(list[JSONObject], projection["human_dimension_distributions"])
    routing = next(r for r in rows if r["dimension"] == "routing" and r["side"] == "baseline")
    assert routing["counts"] == {"1": 1, "2": 1}
    assert routing["reviewer_disagreement"] is True
    assert routing["minimum"] == 1 and routing["maximum"] == 2 and routing["range"] == 1
    records = cast(list[JSONObject], human_projection(workspace.read())["reviews"])
    assert len(records) == 2 and all(r["current"] is True for r in records)


@pytest.mark.parametrize("changed_field", ["config", "case"])
def test_material_drift_stales_comparison_and_refuses_new_review(
    tmp_path: Path, changed_field: str
) -> None:
    workspace = evaluated_workspace(tmp_path)
    original = workspace.read()
    update: dict[str, object]
    with workspace.mutation(original.version) as transaction:
        if changed_field == "config":
            update = {"config": original.config.model_copy(update={"objective_text": "Changed."})}
        else:
            changed = original.cases[0].model_copy(update={"task": "Changed task."})
            update = {"cases": [changed, *original.cases[1:]]}
        transaction.commit(original.model_copy(update=update))
    projection = ComparisonService(workspace).current()
    observed = cast(JSONObject, projection["axes"])
    assert observed["plan"] == "stale" and observed["compatibility"] == "incompatible"
    assert observed["predicates"] == "unknown"
    assert any(
        w["code"] == "FROZEN_COMPARISON_STALE" for w in comparison_warnings(workspace.read())
    )
    version = workspace.read().version
    with pytest.raises(BenchError, match="FROZEN_COMPARISON_STALE"):
        HumanService(workspace).record_review(review_input(workspace), version)
    assert workspace.read().version == version


def test_declared_lower_candidate_score_is_visible_without_automatic_winner(tmp_path: Path) -> None:
    workspace = evaluated_workspace(tmp_path)
    service = HumanService(workspace)
    service.record_review(review_input(workspace), workspace.read().version)
    candidate = next(a for a in workspace.read().attempts if a.slot.side == "candidate")
    entered = review_input(workspace, actor="candidate-reviewer").model_dump(mode="json")
    from bench.comparison import review_target

    entered["attempt_id"] = candidate.attempt_id
    entered["inspection_target_sha256"] = review_target(workspace.read(), candidate.attempt_id)
    artifact = next(a for a in workspace.read().artifacts if a.attempt_id == candidate.attempt_id)
    entered["dimensions"]["routing"] = {
        "score": 1,
        "applicability_reason": "Synthetic lower routing observation.",
        "evidence": [
            {
                "artifact_id": artifact.artifact_id,
                "sha256": artifact.sha256,
                "start_byte": 0,
                "end_byte": 1,
            }
        ],
    }
    service.record_review(HumanReviewInput.model_validate(entered), workspace.read().version)
    projection = ComparisonService(workspace).current()
    assert projection["observed_human_score_differences"]
    assert any(
        w["code"] == "HUMAN_LOWER_SCORE_OBSERVED" for w in comparison_warnings(workspace.read())
    )
    assert projection["quality_winner"] is None
