"""Bounded dimension observations and visible regressions without opaque totals."""

from collections import Counter
from typing import cast

from bench.human_models import DIMENSIONS, HumanMetadata
from bench.models import Attempt, WorkspaceState
from bench.types import JSONObject, JSONValue


def human_dimension_distributions(
    state: WorkspaceState, attempts: list[Attempt]
) -> list[JSONValue]:
    observations: dict[tuple[str, str, str], list[JSONObject]] = {}
    expected: dict[tuple[str, str, str], set[str]] = {}
    for attempt in attempts:
        for dimension in DIMENSIONS:
            key = (attempt.slot.case_id, attempt.slot.side, dimension)
            expected.setdefault(key, set()).add(attempt.attempt_id)
            observations.setdefault(key, []).extend(_judgments(state, attempt, dimension))
    return [
        _human_summary(key, values, expected[key]) for key, values in sorted(observations.items())
    ]


def _judgments(state: WorkspaceState, attempt: Attempt, dimension: str) -> list[JSONObject]:
    from bench.comparison import review_current

    reviews = [
        r
        for r in state.human_reviews
        if r.get("attempt_id") == attempt.attempt_id and review_current(state, r)
    ]
    result: list[JSONObject] = []
    for record in reviews:
        parsed = HumanMetadata.model_validate(record)
        dimensions = cast(JSONObject, parsed.model_dump(mode="json")["dimensions"])
        result.append(
            {
                "review_id": parsed.record_id,
                "attempt_id": attempt.attempt_id,
                "origin": parsed.origin,
                "declared_independence": parsed.independence,
                "score": dimensions.get(dimension),
            }
        )
    return result


def _human_summary(
    key: tuple[str, str, str], values: list[JSONObject], expected: set[str]
) -> JSONObject:
    scores = [v["score"] for v in values if type(v["score"]) is int]
    counts = Counter(str(v["score"]) for v in values)
    return {
        "case_id": key[0],
        "side": key[1],
        "dimension": key[2],
        "counts": dict(counts),
        "observations": cast(list[JSONValue], values),
        "minimum": min(scores) if scores else None,
        "maximum": max(scores) if scores else None,
        "range": max(scores) - min(scores) if scores else None,
        "pending": {str(v["attempt_id"]) for v in values} != expected,
        "expected_attempts": len(expected),
        "score_variation": len(set(scores)) > 1,
        "reviewer_disagreement": _reviewer_disagreement(values),
    }


def _reviewer_disagreement(values: list[JSONObject]) -> bool:
    judgments: dict[str, set[str]] = {}
    for value in values:
        judgments.setdefault(str(value["attempt_id"]), set()).add(str(value["score"]))
    return any(len(scores) > 1 for scores in judgments.values())


def human_regressions(state: WorkspaceState, attempts: list[Attempt]) -> list[JSONObject]:
    observations: dict[tuple[str, str], dict[str, JSONObject]] = {}
    for value in human_dimension_distributions(state, attempts):
        row = cast(JSONObject, value)
        key = str(row["case_id"]), str(row["dimension"])
        observations.setdefault(key, {})[str(row["side"])] = row
    return _human_regression_rows(observations)


def _human_regression_rows(
    observations: dict[tuple[str, str], dict[str, JSONObject]],
) -> list[JSONObject]:
    result: list[JSONObject] = []
    for (case, dimension), sides in sorted(observations.items()):
        baseline = sides.get("baseline", {}).get("minimum")
        candidate = sides.get("candidate", {}).get("minimum")
        if type(baseline) is int and type(candidate) is int and candidate < baseline:
            result.append(
                {
                    "case_id": case,
                    "dimension": dimension,
                    "baseline_minimum": baseline,
                    "candidate_minimum": candidate,
                    "interpretation": "Observed lower declared score; no statistical inference.",
                }
            )
    return result


def predicate_regressions(state: WorkspaceState, attempts: list[Attempt]) -> list[JSONObject]:
    from bench.comparison_axes import grade_current

    lookup = {a.attempt_id: a for a in attempts}
    latest = {g.attempt_id: g for g in state.grades if g.attempt_id in lookup}
    observations: dict[tuple[str, str], dict[str, Counter[str]]] = {}
    for grade in latest.values():
        if not grade_current(state, grade):
            continue
        attempt = lookup[grade.attempt_id]
        for predicate in grade.results:
            key = (attempt.slot.case_id, predicate.name)
            sides = observations.setdefault(key, {"baseline": Counter(), "candidate": Counter()})
            sides[attempt.slot.side][predicate.status] += 1
    return _predicate_regression_rows(observations)


def _predicate_regression_rows(
    observations: dict[tuple[str, str], dict[str, Counter[str]]],
) -> list[JSONObject]:
    result: list[JSONObject] = []
    for (case, predicate), sides in sorted(observations.items()):
        if sides["baseline"]["pass"] and sides["candidate"]["fail"]:
            result.append(
                {
                    "case_id": case,
                    "predicate": predicate,
                    "baseline_counts": dict(sides["baseline"]),
                    "candidate_counts": dict(sides["candidate"]),
                    "interpretation": "Observed pass/fail regression; all repetitions retained.",
                }
            )
    return result
