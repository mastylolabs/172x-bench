"""Explicit simulation exercises the actual CLI/service/report boundary; no actual quality claim."""

import json
from pathlib import Path
from typing import cast

from core_support import SuccessfulExecutor, create_workspace, freeze_workspace
from typer.testing import CliRunner

from bench.cli import create_app
from bench.delivery_models import ExportSelection
from bench.delivery_projection import workspace_projection
from bench.export import ExportService
from bench.grading import GradingService
from bench.human import HumanService
from bench.human_models import DIMENSIONS, HumanReviewInput
from bench.jsonio import canonical_bytes, parse_json
from bench.protocols import AttemptContext, ExecutionResult
from bench.runner import RunService
from bench.types import JSONObject, JSONValue
from bench.workspace import Workspace

CANARY = "PRIVATE-TOKEN-owner@example.invalid"


class CanaryExecutor(SuccessfulExecutor):
    def execute(self, context: AttemptContext) -> ExecutionResult:
        observed = super().execute(context)
        capture = observed.result.capture.model_copy(
            update={
                "reasons": [CANARY],
                "channels": {**observed.result.capture.channels, CANARY: "complete"},
            }
        )
        result = observed.result.model_copy(
            update={
                "capture": capture,
                "provider_model_observed": CANARY,
                "provider_model_unavailable_reason": CANARY,
                "monetary_amount": CANARY,
            }
        )
        return ExecutionResult(result, observed.artifacts)


def test_sixty_slot_simulation_is_retained_by_cli_and_both_export_formats(tmp_path: Path) -> None:
    workspace = create_workspace(tmp_path)
    plan_id = freeze_workspace(workspace)
    RunService(workspace, SuccessfulExecutor()).run(workspace.read().version, plan_id)
    result = CliRunner().invoke(
        create_app(), ["compare", "--workspace", str(workspace.path), "--json"]
    )
    assert result.exit_code == 4
    preview = cast(JSONObject, json.loads(result.output))
    comparison = cast(JSONObject, preview["comparison"])
    _assert_all_slots(comparison)
    assert preview["evidence_lane"] == "synthetic_simulation"
    _assert_inspection_targets(comparison, workspace)
    selection = ExportSelection.model_validate({"projection_sha256": preview["projection_sha256"]})
    record = ExportService(workspace).export(selection, workspace.read().version)
    root = workspace.path / "exports" / record.export_id
    delivered = cast(JSONObject, parse_json((root / "comparison.json").read_bytes(), 16777216))
    assert delivered["comparison"] == comparison
    markdown = (root / "report.md").read_text()
    for attempt in cast(list[JSONObject], comparison["attempts"]):
        assert str(attempt["attempt_id"]) in markdown
    assert (
        "Human review pending" in canonical_bytes(delivered).decode()
        or cast(JSONObject, comparison["axes"])["human"] == "pending"
    )


def _assert_all_slots(comparison: JSONObject) -> None:
    slots = cast(list[JSONObject], comparison["slots"])
    attempts = cast(list[JSONObject], comparison["attempts"])
    assert comparison["expected_slots"] == 60
    assert len(slots) == 60 and len(attempts) == 60
    keys = {(str(row["case_id"]), str(row["side"]), int(str(row["rep_index"]))) for row in slots}
    assert len(keys) == 60
    assert {str(row["side"]) for row in slots} == {"baseline", "candidate"}
    assert all(row["completed"] is True for row in slots)


def _assert_inspection_targets(comparison: JSONObject, workspace: Workspace) -> None:
    from bench.comparison import baseline_target, decision_target, review_target

    state = workspace.read()
    assert comparison["baseline_inspection_target_sha256"] == baseline_target(state)
    assert comparison["decision_inspection_target_sha256"] == decision_target(state)
    targets = cast(JSONObject, comparison["review_inspection_targets"])
    assert set(targets) == {attempt.attempt_id for attempt in state.attempts}
    assert all(
        targets[attempt.attempt_id] == review_target(state, attempt.attempt_id)
        for attempt in state.attempts
    )


def test_empty_structural_projection_has_explicit_withheld_counts(tmp_path: Path) -> None:
    workspace = create_workspace(tmp_path)
    preview = workspace_projection(workspace)
    assert preview.disclosure["case_task_count_withheld"] == 10
    assert preview.disclosure["case_label_count_withheld"] == 10
    assert preview.disclosure["raw_count_withheld"] == len(workspace.read().artifacts)
    assert preview.disclosure["objective"] == "withheld"
    assert preview.selected_data == {}


def test_invalid_selection_id_does_not_silently_omit_requested_data(tmp_path: Path) -> None:
    from bench.exceptions import BenchError

    workspace = create_workspace(tmp_path)
    preview = workspace_projection(workspace)
    selection = ExportSelection(
        projection_sha256=preview.projection_sha256,
        raw_artifact_ids=["12345678-1234-4234-8234-123456789012"],
    )
    try:
        ExportService(workspace).export(selection, workspace.read().version)
    except BenchError as exc:
        assert exc.code == "SELECTION_ID_UNKNOWN"
    else:
        raise AssertionError("unknown requested inventory was silently omitted")
    assert workspace.read().pending == []
    assert cast(list[JSONValue], workspace.read().exports) == []


def test_private_capture_model_price_and_human_contents_require_selection(tmp_path: Path) -> None:
    workspace = create_workspace(tmp_path, ["patch-parse"], repetitions=1)
    plan_id = freeze_workspace(workspace)
    RunService(workspace, CanaryExecutor()).run(workspace.read().version, plan_id)
    attempt = workspace.read().attempts[0]
    _assert_private_show_requires_exact_artifact(workspace)
    GradingService(workspace).grade(attempt.attempt_id, workspace.read().version)
    record = _enter_synthetic_review(workspace)
    preview = workspace_projection(workspace)
    assert CANARY.encode() not in canonical_bytes(preview)
    selection = ExportSelection(projection_sha256=preview.projection_sha256)
    default = ExportService(workspace).export(selection, workspace.read().version)
    root = workspace.path / "exports" / default.export_id
    assert CANARY.encode() not in (root / "comparison.json").read_bytes()
    assert CANARY not in (root / "report.md").read_text()
    chosen = ExportSelection(
        projection_sha256=workspace_projection(workspace).projection_sha256,
        sections=["human_details"],
        human_record_ids=[record],
    )
    disclosed = workspace_projection(workspace, chosen)
    assert CANARY.encode() in canonical_bytes(disclosed.selected_data)
    assert disclosed.disclosure["human_narrative_count_withheld"] == 0


def _assert_private_show_requires_exact_artifact(workspace: Workspace) -> None:
    attempt = workspace.read().attempts[0]
    command = ["show", attempt.attempt_id, "--workspace", str(workspace.path), "--json"]
    default = CliRunner().invoke(create_app(), command)
    assert default.exit_code == 0
    assert CANARY not in default.output
    assert attempt.result_artifact_id is not None
    selected = CliRunner().invoke(
        create_app(), [*command, "--artifact", attempt.result_artifact_id]
    )
    assert selected.exit_code == 0
    assert CANARY in selected.output
    payload = cast(JSONObject, json.loads(selected.output))
    raw = cast(JSONObject, payload["private_artifact"])
    assert raw["sha256"] == attempt.result_sha256
    assert "\x1b" not in selected.output


def _enter_synthetic_review(workspace: "Workspace") -> str:
    from bench.comparison import review_target

    state = workspace.read()
    attempt = state.attempts[0]
    case = next(case for case in state.cases if case.case_id == attempt.slot.case_id)
    dimensions: JSONObject = {
        dimension: {
            "score": 2 if case.rubric_applicability.get(dimension, True) else "not_applicable",
            "applicability_reason": "Synthetic fixture applicability.",
            "evidence": [],
        }
        for dimension in DIMENSIONS
    }
    review = HumanReviewInput.model_validate(
        {
            "schema_version": 1,
            "origin": "synthetic_simulation",
            "actor": CANARY,
            "inspection_time_utc": "2026-10-04T00:00:00+00:00",
            "inspected": True,
            "inspection_target_sha256": review_target(state, attempt.attempt_id),
            "rationale": CANARY,
            "attempt_id": attempt.attempt_id,
            "response_author": "synthetic-author",
            "independence": "independent",
            "independence_limits": [],
            "dimensions": dimensions,
            "critical_findings": [],
        }
    )
    return HumanService(workspace).record_review(review, state.version).record_id
