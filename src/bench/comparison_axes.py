"""Orthogonal comparison status without collapsing historical facts into a winner."""

from bench.jsonio import digest
from bench.models import Attempt, Grade, WorkspaceState
from bench.types import JSONObject


def grade_current(state: WorkspaceState, grade: Grade) -> bool:
    invalidated = set(state.invalidated_ids)
    if grade.grade_id in invalidated or grade.attempt_id in invalidated:
        return False
    attempts = [a for a in state.attempts if a.attempt_id == grade.attempt_id]
    if not attempts or attempts[0].result_sha256 != grade.result_sha256:
        return False
    if not _grade_material_current(state, attempts[0]):
        return False
    available = {a.artifact_id for a in state.artifacts if a.availability == "present"}
    return set(grade.evidence_ids) <= available


def _grade_material_current(state: WorkspaceState, attempt: Attempt) -> bool:
    plan = state.frozen_plan
    case_id = attempt.slot.case_id
    cases = [case for case in state.cases if case.case_id == case_id]
    if plan is None or len(cases) != 1:
        return False
    if digest("bench.case.v1", cases[0]) != plan.case_manifest_sha256.get(case_id):
        return False
    return digest("bench.config.v1", state.config) == plan.config_sha256


def execution_axis(state: WorkspaceState, rows: list[JSONObject]) -> str:
    processes = {row["process"] for row in rows}
    if "termination_unknown" in processes:
        return "termination_unknown"
    if state.active_attempt_id:
        return "running"
    if not rows:
        return "not_started"
    return "finished" if processes == {"finished"} else "partial"


def predicate_axis(rows: list[JSONObject]) -> str:
    if any(row["grade_current"] is True and row["critical_failure"] is True for row in rows):
        return "critical_failed"
    if any(row["grade_current"] is False and row["grade_id"] is not None for row in rows):
        return "unknown"
    if any(row["grade_unknown"] is True for row in rows):
        return "unknown"
    return "clear" if rows else "ungraded"


def capture_axis(rows: list[JSONObject]) -> str:
    captures = [row.get("capture") for row in rows]
    complete = bool(rows) and all(
        isinstance(c, dict) and c.get("complete") is True for c in captures
    )
    return "complete" if complete else "incomplete"


def repetition_axis(state: WorkspaceState, rows: list[JSONObject]) -> str:
    if state.config.repetitions < 3:
        return "incomplete"
    slots = {
        (str(r["case_id"]), str(r["side"]), str(r["rep_index"]))
        for r in rows
        if _repetition_eligible(r)
    }
    if state.frozen_plan and len(slots) == len(state.frozen_plan.schedule):
        return "complete"
    return "incomplete"


def _repetition_eligible(row: JSONObject) -> bool:
    capture = row.get("capture")
    return (
        row.get("process") == "finished"
        and isinstance(capture, dict)
        and capture.get("complete") is True
    )


def _review_sets(state: WorkspaceState, ids: set[str]) -> tuple[list[JSONObject], list[JSONObject]]:
    from bench.comparison import review_current

    reviews = [r for r in state.human_reviews if r.get("attempt_id") in ids]
    return reviews, [r for r in reviews if review_current(state, r)]


def _disagreement(ids: set[str], current: list[JSONObject]) -> bool:
    from bench.jsonio import digest

    for attempt_id in ids:
        judgments = {
            digest("bench-human-dimensions-v1", r.get("dimensions"))
            for r in current
            if r.get("attempt_id") == attempt_id
        }
        if len(judgments) > 1:
            return True
    return False


def human_axis(state: WorkspaceState, rows: list[JSONObject]) -> str:
    ids = {str(row["attempt_id"]) for row in rows}
    reviews, current = _review_sets(state, ids)
    if reviews and not current:
        return "stale"
    coverage = {str(r.get("attempt_id")) for r in current}
    if not current or coverage != ids:
        return "pending"
    if _disagreement(ids, current):
        return "disagreeing"
    limited = any(r.get("independence") != "independent" for r in current)
    return "author_limited" if limited else "reviewed"


def baseline_axis(state: WorkspaceState) -> str:
    from bench.comparison import accepted_baseline, baseline_current

    accepted = accepted_baseline(state)
    if accepted:
        return "accepted_limited" if accepted.get("limited") else "accepted_current"
    if not state.baselines:
        return "unaccepted"
    return "rejected" if baseline_current(state, state.baselines[-1]) else "stale"


def adoption_axis(state: WorkspaceState) -> str:
    from bench.comparison import _decision_current

    current = [r for r in state.decisions if _decision_current(state, r)]
    if not current:
        return "stale" if state.decisions else "pending"
    return {"adopt": "adopt_recorded", "reject": "reject_recorded", "defer": "deferred"}.get(
        str(current[-1].get("action")), "pending"
    )


def plan_axis(state: WorkspaceState) -> str:
    from bench.adapters.registry import implementation_hash

    plan = state.frozen_plan
    if plan is None:
        return "draft"
    current_cases = {case.case_id: digest("bench.case.v1", case) for case in state.cases}
    facts = (
        digest("bench.config.v1", state.config) == plan.config_sha256,
        current_cases == plan.case_manifest_sha256,
        all(
            item.availability == "present"
            for item in state.artifacts
            if item.kind.startswith(("input:", "reference:", "approved:", "case:"))
        ),
    )
    if not all(facts):
        return "stale"
    if (
        plan.profile.lane == "actual"
        and plan.profile.implementation_sha256 != implementation_hash()
    ):
        return "stale"
    return "frozen"


def compatibility_axis(state: WorkspaceState, rows: list[JSONObject]) -> str:
    plan = state.frozen_plan
    if plan_axis(state) == "stale":
        return "incompatible"
    if any(row.get("provider_model_matches_config") is False for row in rows):
        return "incompatible"
    if plan is None or not plan.profile.admitted or plan.profile.lane != "actual":
        return "limited_unknown"
    if not rows or any(row.get("provider_model_matches_config") is not True for row in rows):
        return "limited_unknown"
    return "compatible"


def axes(state: WorkspaceState, rows: list[JSONObject]) -> JSONObject:
    return {
        "plan": plan_axis(state),
        "execution": execution_axis(state, rows),
        "capture": capture_axis(rows),
        "predicates": predicate_axis(rows),
        "repetitions": repetition_axis(state, rows),
        "compatibility": compatibility_axis(state, rows),
        "human": human_axis(state, rows),
        "baseline": baseline_axis(state),
        "adoption": adoption_axis(state),
        "cleanup": state.cleanup_state,
    }
