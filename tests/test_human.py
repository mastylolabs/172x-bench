"""Declared synthetic reviewers exercise human gates without inventing real approvals."""

from pathlib import Path
from typing import cast

import pytest
from core_support import SuccessfulExecutor, create_workspace, freeze_workspace
from pydantic import ValidationError

from bench.comparison import (
    ComparisonService,
    baseline_target,
    comparison_warnings,
    decision_target,
    human_projection,
    review_current,
    review_target,
)
from bench.exceptions import BenchError, StorageError
from bench.grading import GradingService
from bench.human import HumanService
from bench.human_models import DIMENSIONS, BaselineInput, DecisionInput, HumanReviewInput
from bench.models import FileIdentity
from bench.retention import RetentionService
from bench.retention_models import CleanupSelection
from bench.runner import RunService
from bench.types import JSONObject
from bench.workspace import Workspace, WorkspaceTransaction

CANARY = "PRIVATE-HUMAN-RATIONALE-NOT-DEFAULT-EXPORT"


def evaluated_workspace(tmp_path: Path) -> Workspace:
    workspace = create_workspace(tmp_path, ["patch-parse"], repetitions=1)
    executor = SuccessfulExecutor()
    plan_id = freeze_workspace(workspace, executor.profile)
    state = RunService(workspace, executor).run(workspace.read().version, plan_id)
    for attempt in state.attempts:
        GradingService(workspace).grade(attempt.attempt_id, workspace.read().version)
    return workspace


def declaration(target: str) -> JSONObject:
    return {
        "schema_version": 1,
        "origin": "synthetic_simulation",
        "actor": "synthetic-reviewer",
        "inspection_time_utc": "2026-10-04T00:00:00+00:00",
        "inspected": True,
        "inspection_target_sha256": target,
        "rationale": CANARY,
    }


def review_input(workspace: Workspace, actor: str = "synthetic-reviewer") -> HumanReviewInput:
    state = workspace.read()
    attempt = state.attempts[0]
    case = next(c for c in state.cases if c.case_id == attempt.slot.case_id)
    dimensions: JSONObject = {
        dimension: {
            "score": 2 if case.rubric_applicability.get(dimension, True) else "not_applicable",
            "applicability_reason": "Declared fixture rubric.",
            "evidence": [],
        }
        for dimension in DIMENSIONS
    }
    return HumanReviewInput.model_validate(
        {
            **declaration(review_target(state, attempt.attempt_id)),
            "actor": actor,
            "attempt_id": attempt.attempt_id,
            "response_author": "synthetic-author",
            "independence": "independent",
            "independence_limits": [],
            "dimensions": dimensions,
            "critical_findings": [],
        }
    )


def warnings(workspace: Workspace, side: str | None = None) -> list[str]:
    return [str(warning["warning_id"]) for warning in comparison_warnings(workspace.read(), side)]


def accept_baseline(workspace: Workspace) -> str:
    entered = BaselineInput.model_validate(
        {
            **declaration(baseline_target(workspace.read())),
            "action": "accepted",
            "review_ids": [],
            "acknowledged_warning_ids": warnings(workspace, "baseline"),
        }
    )
    return HumanService(workspace).record_baseline(entered, workspace.read().version).record_id


def test_human_records_remain_separate_from_execution_and_do_not_leak_rationale(
    tmp_path: Path,
) -> None:
    workspace = evaluated_workspace(tmp_path)
    initial = ComparisonService(workspace).current()
    assert cast(JSONObject, initial["axes"])["human"] == "pending"
    assert cast(JSONObject, initial["axes"])["baseline"] == "unaccepted"
    assert cast(JSONObject, initial["axes"])["adoption"] == "pending"
    record = HumanService(workspace).record_review(
        review_input(workspace), workspace.read().version
    )
    state = workspace.read()
    assert review_current(state, state.human_reviews[0])
    assert record.input.origin == "synthetic_simulation"
    assert CANARY not in str(human_projection(state))
    assert CANARY not in str(ComparisonService(workspace).current())
    assert state.baselines == [] and state.decisions == []


@pytest.mark.parametrize("field,value", [("schema_version", True), ("inspected", 1)])
def test_coerced_declarations_refuse(tmp_path: Path, field: str, value: object) -> None:
    workspace = evaluated_workspace(tmp_path)
    data = review_input(workspace).model_dump(mode="json")
    data[field] = value
    with pytest.raises(ValidationError):
        HumanReviewInput.model_validate(data)


def test_low_scores_require_bound_evidence_and_independence_is_declared(tmp_path: Path) -> None:
    workspace = evaluated_workspace(tmp_path)
    data = review_input(workspace).model_dump(mode="json")
    data["dimensions"]["routing"]["score"] = 1
    with pytest.raises(ValidationError, match="LOW_SCORE_EVIDENCE_REQUIRED"):
        HumanReviewInput.model_validate(data)
    artifact = next(a for a in workspace.read().artifacts if a.attempt_id == data["attempt_id"])
    reference = {
        "artifact_id": artifact.artifact_id,
        "sha256": artifact.sha256,
        "start_byte": 0,
        "end_byte": 1,
    }
    data["dimensions"]["routing"]["evidence"] = [reference]
    record = HumanService(workspace).record_review(
        HumanReviewInput.model_validate(data), workspace.read().version
    )
    assert record.input.rationale == CANARY
    data["actor"] = data["response_author"]
    with pytest.raises(ValidationError, match="INDEPENDENCE_AUTHOR_MATCHES_REVIEWER"):
        HumanReviewInput.model_validate(data)


def test_actual_origin_cannot_turn_synthetic_execution_into_actual_review(tmp_path: Path) -> None:
    workspace = evaluated_workspace(tmp_path)
    entered = review_input(workspace).model_copy(update={"origin": "actual_local_entry"})
    with pytest.raises(BenchError, match="SIMULATED_ATTEMPT_REQUIRES_SIMULATED_REVIEW"):
        HumanService(workspace).record_review(entered, workspace.read().version)
    assert workspace.read().human_reviews == []


def test_unaccepted_baseline_allows_only_defer_and_warnings_require_exact_ack(
    tmp_path: Path,
) -> None:
    workspace = evaluated_workspace(tmp_path)
    data = {
        **declaration(decision_target(workspace.read())),
        "action": "adopt",
        "baseline_record_id": None,
        "evidence": [],
        "acknowledged_warning_ids": warnings(workspace),
    }
    with pytest.raises(BenchError, match="CURRENT_ACCEPTED_BASELINE_REQUIRED"):
        HumanService(workspace).record_decision(
            DecisionInput.model_validate(data), workspace.read().version
        )
    data["action"] = "defer"
    data["acknowledged_warning_ids"] = []
    with pytest.raises(BenchError, match="HUMAN_WARNING_ACKNOWLEDGMENT_REQUIRED"):
        HumanService(workspace).record_decision(
            DecisionInput.model_validate(data), workspace.read().version
        )
    data["acknowledged_warning_ids"] = warnings(workspace)
    HumanService(workspace).record_decision(
        DecisionInput.model_validate(data), workspace.read().version
    )
    assert (
        cast(JSONObject, ComparisonService(workspace).current()["axes"])["adoption"] == "deferred"
    )


def test_limited_baseline_and_adoption_are_explicit_and_current_after_recording(
    tmp_path: Path,
) -> None:
    workspace = evaluated_workspace(tmp_path)
    baseline_id = accept_baseline(workspace)
    comparison = ComparisonService(workspace).current()
    assert cast(JSONObject, comparison["axes"])["baseline"] == "accepted_limited"
    data = {
        **declaration(decision_target(workspace.read())),
        "action": "adopt",
        "baseline_record_id": baseline_id,
        "evidence": [],
        "acknowledged_warning_ids": warnings(workspace),
    }
    HumanService(workspace).record_decision(
        DecisionInput.model_validate(data), workspace.read().version
    )
    current = human_projection(workspace.read())
    assert cast(JSONObject, cast(list[object], current["decisions"])[-1])["current"] is True
    assert (
        cast(JSONObject, ComparisonService(workspace).current()["axes"])["adoption"]
        == "adopt_recorded"
    )


def test_raw_removal_invalidates_prior_review_baseline_and_decision(tmp_path: Path) -> None:
    workspace = evaluated_workspace(tmp_path)
    HumanService(workspace).record_review(review_input(workspace), workspace.read().version)
    accept_baseline(workspace)
    artifact = next(
        a
        for a in workspace.read().artifacts
        if a.attempt_id == workspace.read().attempts[0].attempt_id
    )
    retention = RetentionService(workspace)
    plan = retention.plan(CleanupSelection(artifact_ids=[artifact.artifact_id]))
    retention.apply(plan, workspace.read().version, plan.plan_id)
    state = workspace.read()
    assert not review_current(state, state.human_reviews[0])
    assert (
        ComparisonService(workspace).current()["baseline_state"] == "no_current_accepted_baseline"
    )
    assert state.human_reviews and state.baselines


def test_interrupted_human_record_recovers_same_declared_bytes_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = evaluated_workspace(tmp_path)
    service = HumanService(workspace)
    writer = WorkspaceTransaction.write_bytes

    def fail_record(transaction: WorkspaceTransaction, relative: str, data: bytes) -> FileIdentity:
        if relative.startswith("human/"):
            raise StorageError("SIMULATED_HUMAN_RECORD_WRITE_FAILURE")
        return writer(transaction, relative, data)

    monkeypatch.setattr(WorkspaceTransaction, "write_bytes", fail_record)
    entered = review_input(workspace)
    with pytest.raises(StorageError):
        service.record_review(entered, workspace.read().version)
    pending = workspace.read()
    assert pending.pending[0].kind == "record" and not pending.human_reviews
    monkeypatch.setattr(WorkspaceTransaction, "write_bytes", writer)
    recovered = service.recover(pending.version)
    assert recovered.pending == [] and len(recovered.human_reviews) == 1
    assert (
        recovered.human_reviews[0]["inspection_target_sha256"] == entered.inspection_target_sha256
    )
