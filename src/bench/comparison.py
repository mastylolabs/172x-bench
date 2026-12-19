"""Independent comparison axes and immutable inspection identities."""

from collections import Counter
from typing import cast

from bench.comparison_axes import axes, grade_current, plan_axis
from bench.comparison_distributions import (
    human_dimension_distributions,
    human_regressions,
    predicate_regressions,
)
from bench.exceptions import BenchError
from bench.human_models import DIMENSIONS, HumanMetadata
from bench.jsonio import digest
from bench.models import Attempt, WorkspaceState
from bench.types import JSONObject, JSONValue
from bench.workspace import Workspace


def review_target(state: WorkspaceState, attempt_id: str) -> str:
    attempts = [item for item in state.attempts if item.attempt_id == attempt_id]
    if len(attempts) != 1 or attempts[0].result_sha256 is None:
        raise BenchError("REVIEW_RESULT_REQUIRED", attempt_id)
    attempt = attempts[0]
    return digest(
        "bench-review-inspection-v1",
        {
            "attempt": attempt.model_dump(mode="json"),
            "current_config_sha256": digest("bench.config.v1", state.config),
            "current_case_sha256": _case_identity(state, attempt.slot.case_id),
            "grades": [
                g.model_dump(mode="json") for g in state.grades if g.attempt_id == attempt_id
            ],
            "artifacts": [
                a.model_dump(mode="json") for a in state.artifacts if a.attempt_id == attempt_id
            ],
            "invalidated": sorted(set(state.invalidated_ids) & _attempt_ids(state, attempt_id)),
        },
    )


def _case_identity(state: WorkspaceState, case_id: str) -> str | None:
    cases = [case for case in state.cases if case.case_id == case_id]
    return digest("bench.case.v1", cases[0]) if cases else None


def _attempt_ids(state: WorkspaceState, attempt_id: str) -> set[str]:
    return (
        {attempt_id}
        | {g.grade_id for g in state.grades if g.attempt_id == attempt_id}
        | {a.artifact_id for a in state.artifacts if a.attempt_id == attempt_id}
    )


def review_current(state: WorkspaceState, record: JSONObject) -> bool:
    if plan_axis(state) != "frozen":
        return False
    attempt_id = record.get("attempt_id")
    if not isinstance(attempt_id, str) or record.get("record_id") in state.invalidated_ids:
        return False
    try:
        target = review_target(state, attempt_id)
    except BenchError:
        return False
    return (
        record.get("inspection_target_sha256") == target and record.get("availability") == "present"
    )


def _basis(state: WorkspaceState, side: str | None = None) -> JSONObject:
    plan = _plan_projection(state)
    attempts = _selected_attempts(state, side)
    ids = {a.attempt_id for a in attempts}
    return {
        "plan_id": plan["plan_id"],
        "comparison_key": plan["comparison_key"],
        "current_config_sha256": digest("bench.config.v1", state.config),
        "current_cases_sha256": digest(
            "bench-current-cases-v1", [c.model_dump(mode="json") for c in state.cases]
        ),
        "attempts": cast(list[JSONValue], [a.model_dump(mode="json") for a in attempts]),
        "grades": cast(
            list[JSONValue],
            [g.model_dump(mode="json") for g in state.grades if g.attempt_id in ids],
        ),
        "artifacts": cast(
            list[JSONValue],
            [a.model_dump(mode="json") for a in state.artifacts if a.attempt_id in ids],
        ),
        "reviews": cast(
            list[JSONValue], [r for r in state.human_reviews if r.get("attempt_id") in ids]
        ),
        "invalidated_ids": cast(list[JSONValue], sorted(state.invalidated_ids)),
    }


def _selected_attempts(state: WorkspaceState, side: str | None = None) -> list[Attempt]:
    if state.frozen_plan is None:
        return []
    attempts = [a for a in state.attempts if a.slot.plan_id == state.frozen_plan.plan_id]
    return [a for a in attempts if a.slot.side == side] if side else attempts


def baseline_target(state: WorkspaceState) -> str:
    return digest("bench-baseline-inspection-v1", _basis(state, "baseline"))


def baseline_current(state: WorkspaceState, record: JSONObject) -> bool:
    return (
        plan_axis(state) == "frozen"
        and record.get("inspection_target_sha256") == baseline_target(state)
        and record.get("record_id") not in state.invalidated_ids
        and record.get("availability") == "present"
    )


def accepted_baseline(state: WorkspaceState) -> JSONObject | None:
    current = [r for r in state.baselines if baseline_current(state, r)]
    if not current or current[-1].get("action") != "accepted":
        return None
    return current[-1]


def decision_target(state: WorkspaceState) -> str:
    return digest(
        "bench-decision-inspection-v1",
        {
            "comparison": _basis(state),
            "baseline": accepted_baseline(state),
        },
    )


def _decision_current(state: WorkspaceState, record: JSONObject) -> bool:
    return (
        plan_axis(state) == "frozen"
        and record.get("inspection_target_sha256") == decision_target(state)
        and record.get("record_id") not in state.invalidated_ids
        and record.get("availability") == "present"
    )


def human_projection(state: WorkspaceState) -> JSONObject:
    groups: dict[str, list[JSONValue]] = {"reviews": [], "baselines": [], "decisions": []}
    for record in state.human_reviews:
        groups["reviews"].append(_safe_record(record, review_current(state, record)))
    for record in state.baselines:
        groups["baselines"].append(_safe_record(record, baseline_current(state, record)))
    for record in state.decisions:
        groups["decisions"].append(_safe_record(record, _decision_current(state, record)))
    return cast(JSONObject, groups)


def _safe_record(record: JSONObject, current: bool) -> JSONObject:
    record = cast(JSONObject, HumanMetadata.model_validate(record).model_dump(mode="json"))
    allowed = (
        "record_id",
        "artifact_id",
        "attempt_id",
        "kind",
        "origin",
        "action",
        "inspection_target_sha256",
        "independence",
        "dimensions",
        "critical_count",
        "limited",
        "availability",
        "baseline_record_id",
    )
    result = {key: record[key] for key in allowed if key in record}
    result["current"] = current
    result["independence_is_declared"] = True
    return result


def _warning(code: str, subject: str = "") -> JSONObject:
    return {
        "warning_id": digest("bench-warning-v1", {"code": code, "subject": subject}),
        "code": code,
        "subject_id": subject,
    }


def comparison_warnings(state: WorkspaceState, side: str | None = None) -> list[JSONObject]:
    plan = state.frozen_plan
    if plan is None:
        return [_warning("PLAN_NOT_FROZEN")]
    attempts = _selected_attempts(state, side)
    warnings = [_warning("PROVIDER_COST_UNKNOWN"), *_coverage_warnings(state, attempts, side)]
    if plan_axis(state) == "stale":
        warnings.append(_warning("FROZEN_COMPARISON_STALE", plan.plan_id))
    for attempt in attempts:
        warnings.extend(_attempt_warnings(state, attempt))
    if side is None:
        warnings.extend(_regression_warnings(state, attempts))
    return warnings


def _regression_warnings(state: WorkspaceState, attempts: list[Attempt]) -> list[JSONObject]:
    predicates = [
        _warning("PREDICATE_REGRESSION", digest("bench-regression-subject-v1", row))
        for row in predicate_regressions(state, attempts)
    ]
    human = [
        _warning("HUMAN_LOWER_SCORE_OBSERVED", digest("bench-human-regression-subject-v1", row))
        for row in human_regressions(state, attempts)
    ]
    return [*predicates, *human]


def _coverage_warnings(
    state: WorkspaceState, attempts: list[Attempt], side: str | None
) -> list[JSONObject]:
    if state.frozen_plan is None:
        return [_warning("PLAN_NOT_FROZEN")]
    plan = state.frozen_plan
    warnings: list[JSONObject] = []
    expected = [slot for slot in plan.schedule if side is None or slot.side == side]
    completed = {
        (a.slot.case_id, a.slot.side, a.slot.rep_index) for a in attempts if a.process == "finished"
    }
    if len(completed) != len(expected):
        warnings.append(_warning("REPETITIONS_INCOMPLETE"))
    if state.config.repetitions < 3:
        warnings.append(_warning("REPETITIONS_BELOW_THREE"))
    if len(state.cases) != 10:
        warnings.append(_warning("CASE_SUBSET_OR_CUSTOM"))
    return warnings


def _attempt_warnings(state: WorkspaceState, attempt: Attempt) -> list[JSONObject]:
    result: list[JSONObject] = []
    if attempt.origin == "synthetic_simulation":
        result.append(_warning("SIMULATION_IS_NOT_ACTUAL_QUALITY", attempt.attempt_id))
    if attempt.process != "finished":
        result.append(_warning("ATTEMPT_INCOMPLETE", attempt.attempt_id))
    return [*result, *_grade_warnings(state, attempt), *_human_warnings(state, attempt)]


def _grade_warnings(state: WorkspaceState, attempt: Attempt) -> list[JSONObject]:
    result: list[JSONObject] = []
    grades = [g for g in state.grades if g.attempt_id == attempt.attempt_id]
    if not grades or grades[-1].unknown or not grade_current(state, grades[-1]):
        result.append(_warning("GRADE_UNKNOWN", attempt.attempt_id))
    if grades and grades[-1].critical_failure:
        result.append(_warning("CRITICAL_FAILURE", attempt.attempt_id))
    return result


def _human_warnings(state: WorkspaceState, attempt: Attempt) -> list[JSONObject]:
    result: list[JSONObject] = []
    reviews = [
        r
        for r in state.human_reviews
        if r.get("attempt_id") == attempt.attempt_id and review_current(state, r)
    ]
    if not reviews:
        result.append(_warning("HUMAN_REVIEW_PENDING", attempt.attempt_id))
    elif any(r.get("independence") != "independent" for r in reviews):
        result.append(_warning("HUMAN_INDEPENDENCE_LIMITED", attempt.attempt_id))
    if any(r.get("critical_count", 0) != 0 for r in reviews):
        result.append(_warning("HUMAN_CRITICAL_FINDING", attempt.attempt_id))
    return result


def _attempt_projection(
    state: WorkspaceState, attempt: Attempt, workspace: Workspace
) -> JSONObject:
    grades = [g for g in state.grades if g.attempt_id == attempt.attempt_id]
    grade = grades[-1] if grades else None
    result: JSONObject = {
        "attempt_id": attempt.attempt_id,
        "case_id": attempt.slot.case_id,
        "side": attempt.slot.side,
        "rep_index": attempt.slot.rep_index,
        "retry_of": attempt.retry_of,
        "process": attempt.process,
        "origin": attempt.origin,
        "result_sha256": attempt.result_sha256,
        "grade_id": grade.grade_id if grade else None,
        "critical_failure": grade.critical_failure if grade else None,
        "grade_unknown": grade.unknown if grade else True,
        "grade_current": grade_current(state, grade) if grade else False,
        "predicates": cast(
            list[JSONValue],
            [
                {
                    "name": p.name,
                    "status": p.status,
                    "critical": p.critical,
                    "evidence_ids": p.evidence_ids,
                }
                for p in grade.results
            ],
        )
        if grade
        else [],
    }
    result.update(_capture_axis(state, attempt, workspace))
    return result


def _capture_axis(state: WorkspaceState, attempt: Attempt, workspace: Workspace) -> JSONObject:
    from bench.models import AttemptResult

    artifacts = [
        a
        for a in state.artifacts
        if a.artifact_id == attempt.result_artifact_id and a.availability == "present"
    ]
    if not artifacts:
        return {
            "capture": "unavailable",
            "elapsed_seconds": None,
            "usage_tokens": None,
            "monetary_amount": None,
        }
    artifact = artifacts[0]
    result = workspace.read_model(artifact.relative_path, AttemptResult, artifact.byte_length)
    channels = (
        "provider_raw",
        "broker_requests",
        "broker_results",
        "client_outgoing",
        "supervisor",
    )
    return {
        "capture": {
            "complete": result.capture.complete,
            "channels": {name: result.capture.channels.get(name, "missing") for name in channels},
            "other_channel_count": len(set(result.capture.channels) - set(channels)),
            "raw_artifact_ids": cast(list[JSONValue], result.capture.raw_artifact_ids),
            "terminal_observed": result.capture.terminal_observed,
            "quiescence_verified": result.capture.quiescence_verified,
            "teardown_verified": result.capture.teardown_verified,
            "reason_count": len(result.capture.reasons),
        },
        "elapsed_seconds": result.elapsed_seconds,
        "usage_tokens": result.usage_tokens,
        "monetary_amount": None,
        "provider_model_available": result.provider_model_observed is not None,
        "provider_model_matches_config": (
            result.provider_model_observed == state.frozen_plan.configured_model_id
            if result.provider_model_observed is not None and state.frozen_plan is not None
            else None
        ),
    }


def _distributions(rows: list[JSONObject]) -> list[JSONValue]:
    counts: dict[tuple[str, str, str], Counter[str]] = {}
    for row in rows:
        predicates = row.get("predicates", [])
        if not isinstance(predicates, list):
            continue
        for predicate in predicates:
            if not isinstance(predicate, dict):
                continue
            key = (str(row["case_id"]), str(row["side"]), str(predicate["name"]))
            counts.setdefault(key, Counter())[str(predicate["status"])] += 1
    return [
        {"case_id": key[0], "side": key[1], "predicate": key[2], "counts": dict(value)}
        for key, value in sorted(counts.items())
    ]


def _human_distributions(state: WorkspaceState, attempts: list[Attempt]) -> list[JSONValue]:
    result: list[JSONValue] = []
    for attempt in attempts:
        reviews = [
            r
            for r in state.human_reviews
            if r.get("attempt_id") == attempt.attempt_id and review_current(state, r)
        ]
        for dimension in DIMENSIONS:
            scores = [
                cast(JSONObject, r["dimensions"]).get(dimension)
                for r in reviews
                if isinstance(r.get("dimensions"), dict)
            ]
            result.append(
                {
                    "attempt_id": attempt.attempt_id,
                    "dimension": dimension,
                    "scores": scores,
                    "pending": not reviews,
                    "disagreement": len({str(v) for v in scores}) > 1,
                }
            )
    return result


def _slots(state: WorkspaceState, attempts: list[Attempt]) -> list[JSONValue]:
    if state.frozen_plan is None:
        return []
    result: list[JSONValue] = []
    for slot in state.frozen_plan.schedule:
        observations = [a for a in attempts if a.slot == slot]
        result.append(
            {
                "case_id": slot.case_id,
                "side": slot.side,
                "rep_index": slot.rep_index,
                "attempt_ids": [a.attempt_id for a in observations],
                "completed": any(a.process == "finished" for a in observations),
                "missing": not observations,
            }
        )
    return result


def _duration_ranges(rows: list[JSONObject]) -> list[JSONValue]:
    values: dict[tuple[str, str], list[float]] = {}
    for row in rows:
        duration = row.get("elapsed_seconds")
        if isinstance(duration, float):
            values.setdefault((str(row["case_id"]), str(row["side"])), []).append(duration)
    return [
        {
            "case_id": case,
            "side": side,
            "minimum": min(samples),
            "maximum": max(samples),
            "range": max(samples) - min(samples),
            "observations": len(samples),
        }
        for (case, side), samples in sorted(values.items())
    ]


def comparison_projection(state: WorkspaceState, workspace: Workspace) -> JSONObject:
    attempts = _selected_attempts(state)
    rows = [_attempt_projection(state, a, workspace) for a in attempts]
    return {
        "axes": axes(state, rows),
        **_plan_projection(state),
        "observed_attempts": len(attempts),
        "slots": _slots(state, attempts),
        "attempts": cast(list[JSONValue], rows),
        "predicate_distributions": _distributions(rows),
        "human_distributions": _human_distributions(state, attempts),
        "human_dimension_distributions": human_dimension_distributions(state, attempts),
        "observed_regressions": cast(list[JSONValue], predicate_regressions(state, attempts)),
        "observed_human_score_differences": cast(
            list[JSONValue], human_regressions(state, attempts)
        ),
        "duration_ranges": _duration_ranges(rows),
        **_baseline_projection(state),
        "baseline_inspection_target_sha256": baseline_target(state),
        "decision_inspection_target_sha256": decision_target(state),
        "review_inspection_targets": {
            a.attempt_id: review_target(state, a.attempt_id) for a in attempts if a.result_sha256
        },
        "warnings": cast(list[JSONValue], comparison_warnings(state)),
        "provider_cost": "unknown",
        "quality_winner": None,
    }


def _plan_projection(state: WorkspaceState) -> JSONObject:
    plan = state.frozen_plan
    return {
        "plan_id": plan.plan_id if plan else None,
        "comparison_key": plan.comparison_key if plan else None,
        "plan_state": "frozen" if plan else "not_frozen",
        "execution_state": "active" if state.active_attempt_id else "idle",
        "cleanup_state": state.cleanup_state,
        "expected_slots": len(plan.schedule) if plan else 0,
    }


def _baseline_projection(state: WorkspaceState) -> JSONObject:
    baseline = accepted_baseline(state)
    return {
        "baseline_state": "accepted" if baseline else "no_current_accepted_baseline",
        "baseline_record_id": baseline.get("record_id") if baseline else None,
    }


class ComparisonService:
    def __init__(self, workspace: Workspace):
        self.workspace = workspace

    def current(self) -> JSONObject:
        return comparison_projection(self.workspace.read(), self.workspace)

    def history(self) -> JSONObject:
        state = self.workspace.read()
        rows = [_attempt_projection(state, a, self.workspace) for a in state.attempts]
        return {
            "attempts": cast(list[JSONValue], rows),
            "predicate_distributions": _distributions(rows),
            "human_records": human_projection(state),
        }
