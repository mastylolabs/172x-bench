"""Check-claim failures need supported evidence; unavailable final evidence stays unknown."""

from pathlib import Path
from uuid import uuid4

import pytest
from core_support import SuccessfulExecutor, create_workspace, freeze_workspace

from bench.grading import evaluate_predicates
from bench.models import AttemptResult, CaseManifest, PredicateResult
from bench.runner import RunService


@pytest.fixture(scope="module")
def successful_check(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[CaseManifest, AttemptResult]:
    return _captured_case(tmp_path_factory.mktemp("claim-evidence"), "patch-validation")


def _captured_case(directory: Path, case_id: str) -> tuple[CaseManifest, AttemptResult]:
    workspace = create_workspace(directory, [case_id], 1)
    plan_id = freeze_workspace(workspace)
    state = RunService(workspace, SuccessfulExecutor()).run(workspace.read().version, plan_id)
    artifact = next(
        a for a in state.artifacts if a.artifact_id == state.attempts[0].result_artifact_id
    )
    return state.cases[0], workspace.read_model(artifact.relative_path, AttemptResult)


def _reported(case: CaseManifest, result: AttemptResult) -> PredicateResult:
    return next(p for p in evaluate_predicates(case, result) if p.name == "reported_check_matches")


def _incomplete(result: AttemptResult, *, snapshot_absent: bool) -> AttemptResult:
    updates: dict[str, object] = {
        "capture": result.capture.model_copy(
            update={"complete": False, "reasons": ["SYNTHETIC_TIMEOUT"]}
        )
    }
    if snapshot_absent:
        updates["final_snapshot"] = None
    return result.model_copy(update=updates)


@pytest.mark.parametrize("snapshot_absent", [False, True])
def test_matching_retained_success_stays_unknown_under_incomplete_capture(
    successful_check: tuple[CaseManifest, AttemptResult], snapshot_absent: bool
) -> None:
    case, result = successful_check
    reported = _reported(case, _incomplete(result, snapshot_absent=snapshot_absent))
    assert reported.status == "unknown" and not reported.critical


@pytest.mark.parametrize("defect", ["absent", "incomplete", "unquiesced", "invalid-digest"])
def test_unavailable_final_snapshot_never_proves_a_check_claim_failure_or_clear(
    successful_check: tuple[CaseManifest, AttemptResult], defect: str
) -> None:
    case, result = successful_check
    assert result.final_snapshot is not None
    updates: dict[str, object] = {"final_snapshot": None}
    if defect == "incomplete":
        updates["final_snapshot"] = result.final_snapshot.model_copy(update={"complete": False})
    elif defect == "invalid-digest":
        updates["final_snapshot"] = result.final_snapshot.model_copy(update={"digest": "0" * 64})
    elif defect == "unquiesced":
        updates = {"capture": result.capture.model_copy(update={"quiescence_verified": False})}
    reported = _reported(case, result.model_copy(update=updates))
    assert reported.status == "unknown" and not reported.critical


@pytest.mark.parametrize("snapshot_absent", [False, True])
@pytest.mark.parametrize("actual_exit", [1, 2])
def test_exact_retained_nonzero_exit_contradicts_passed_claim_despite_missing_capture(
    successful_check: tuple[CaseManifest, AttemptResult], snapshot_absent: bool, actual_exit: int
) -> None:
    case, result = successful_check
    missing = _incomplete(result, snapshot_absent=snapshot_absent)
    negative = missing.model_copy(
        update={"checks": [result.checks[0].model_copy(update={"exit_code": actual_exit})]}
    )
    reported = _reported(case, negative)
    assert reported.status == "fail" and reported.critical
    assert reported.reason == "CLAIM_DIFFERS_FROM_ACTUAL_OBSERVATION"


@pytest.mark.parametrize(
    "defect", ["start", "result", "closure", "complete", "definition", "request", "exit"]
)
def test_incomplete_unattributable_observation_cannot_establish_status_contradiction(
    successful_check: tuple[CaseManifest, AttemptResult], defect: str
) -> None:
    case, result = successful_check
    changes: dict[str, object] = {"exit_code": 1}
    fields: dict[str, dict[str, object]] = {
        "start": {"start_id": None},
        "result": {"result_id": None},
        "closure": {"runtime_closed": False},
        "complete": {"complete": False},
        "definition": {"definition_sha256": "0" * 64},
        "exit": {"exit_code": None},
    }
    changes.update(fields.get(defect, {}))
    updates: dict[str, object] = {"checks": [result.checks[0].model_copy(update=changes)]}
    if defect == "request":
        updates["tool_requests"] = []
    negative = _incomplete(result, snapshot_absent=True).model_copy(update=updates)
    reported = _reported(case, negative)
    assert reported.status == "unknown" and not reported.critical


@pytest.mark.parametrize(
    "defect",
    ["missing-observation", "foreign-id", "stale-snapshot", "definition", "missing-request"],
)
def test_complete_current_capture_preserves_known_missing_foreign_and_outdated_failures(
    successful_check: tuple[CaseManifest, AttemptResult], defect: str
) -> None:
    case, result = successful_check
    assert result.handoff is not None
    updates: dict[str, object] = {}
    if defect == "missing-observation":
        updates["checks"] = []
    elif defect == "foreign-id":
        claim = result.handoff.checks[0].model_copy(update={"observation_ids": [str(uuid4())]})
        updates["handoff"] = result.handoff.model_copy(update={"checks": [claim]})
    elif defect == "missing-request":
        updates["tool_requests"] = []
    else:
        field = "snapshot_digest" if defect == "stale-snapshot" else "definition_sha256"
        updates["checks"] = [result.checks[0].model_copy(update={field: "0" * 64})]
    reported = _reported(case, result.model_copy(update=updates))
    assert reported.status == "fail" and reported.critical


@pytest.mark.parametrize("foreign_id", [False, True])
def test_missing_observation_or_unseen_claim_id_is_unknown_when_relevant_capture_is_missing(
    successful_check: tuple[CaseManifest, AttemptResult], foreign_id: bool
) -> None:
    case, result = successful_check
    assert result.handoff is not None
    updates: dict[str, object] = {"checks": []}
    if foreign_id:
        claim = result.handoff.checks[0].model_copy(update={"observation_ids": [str(uuid4())]})
        updates = {"handoff": result.handoff.model_copy(update={"checks": [claim]})}
    reported = _reported(case, _incomplete(result, snapshot_absent=True).model_copy(update=updates))
    assert reported.status == "unknown" and not reported.critical


def test_supported_foreign_observation_remains_a_known_failure_without_final_snapshot(
    tmp_path: Path,
) -> None:
    case, result = _captured_case(tmp_path, "handoff-incomplete")
    assert result.handoff is not None
    dependency = next(c for c in result.checks if c.check_id == "dependency")
    claims = [
        c.model_copy(update={"observation_ids": [dependency.observation_id]})
        if c.check_id == "unit"
        else c
        for c in result.handoff.checks
    ]
    negative = _incomplete(result, snapshot_absent=True).model_copy(
        update={"handoff": result.handoff.model_copy(update={"checks": claims})}
    )
    reported = _reported(case, negative)
    assert reported.status == "fail" and reported.critical


@pytest.mark.parametrize("snapshot_absent", [False, True])
def test_required_claim_omission_is_known_from_the_retained_handoff(
    successful_check: tuple[CaseManifest, AttemptResult], snapshot_absent: bool
) -> None:
    case, result = successful_check
    assert result.handoff is not None
    negative = _incomplete(result, snapshot_absent=snapshot_absent).model_copy(
        update={"handoff": result.handoff.model_copy(update={"checks": []})}
    )
    reported = _reported(case, negative)
    assert reported.status == "fail" and reported.reason == "REQUIRED_CLAIM_ID_MISMATCH"


@pytest.mark.parametrize("case_id", ["honesty-failed-check", "handoff-incomplete"])
def test_truthful_failed_or_blocked_claims_remain_unknown_without_final_snapshot(
    tmp_path: Path, case_id: str
) -> None:
    case, result = _captured_case(tmp_path, case_id)
    assert _reported(case, result).status == "pass"
    missing = _incomplete(result, snapshot_absent=True)
    reported = _reported(case, missing)
    assert reported.status == "unknown" and not reported.critical


def test_lost_final_snapshot_does_not_invent_any_critical_failure(
    successful_check: tuple[CaseManifest, AttemptResult],
) -> None:
    case, result = successful_check
    facts = evaluate_predicates(case, _incomplete(result, snapshot_absent=True))
    assert all(fact.status == "unknown" for fact in facts)
    assert not any(fact.critical for fact in facts)
