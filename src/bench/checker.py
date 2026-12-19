"""Stdlib finite-vector controller, shared by isolated checker and protected grader."""

from dataclasses import asdict, dataclass

from bench.evaluator import evaluate_source
from bench.evaluator_values import EvaluationObservation, Unsupported, Value, bounded, strict_equal


@dataclass(frozen=True, slots=True)
class VectorEvaluation:
    vector_id: str
    observation: EvaluationObservation
    matched: bool | None


@dataclass(frozen=True, slots=True)
class CheckEvaluation:
    complete: bool
    exit_code: int | None
    observations: tuple[VectorEvaluation, ...]
    reason: str | None = None

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def evaluate_vectors(
    source: str,
    declared_functions: tuple[str, ...],
    function: str,
    vectors: list[dict[str, object]],
) -> CheckEvaluation:
    if not 1 <= len(vectors) <= 64:
        return CheckEvaluation(False, None, (), "VECTOR_COUNT_BOUND")
    observations: list[VectorEvaluation] = []
    total_steps = 0
    try:
        _unique_ids(vectors)
        for vector in vectors:
            observation = _observe(source, declared_functions, function, vector)
            total_steps += observation.steps
            if total_steps > 1280000:
                return CheckEvaluation(False, None, tuple(observations), "CASE_STEP_BOUND")
            observations.append(
                VectorEvaluation(str(vector["id"]), observation, _matches(observation, vector))
            )
    except (Unsupported, KeyError, TypeError, ValueError):
        return CheckEvaluation(False, None, tuple(observations), "VECTOR_INVALID")
    complete = all(item.matched is not None for item in observations)
    exit_code = int(any(item.matched is False for item in observations)) if complete else None
    return CheckEvaluation(
        complete, exit_code, tuple(observations), None if complete else "UNSUPPORTED_SOLUTION_FORM"
    )


def _unique_ids(vectors: list[dict[str, object]]) -> None:
    ids = [vector["id"] for vector in vectors]
    if any(type(identity) is not str for identity in ids) or len(set(ids)) != len(ids):
        raise Unsupported("VECTOR_IDS_INVALID")


def _observe(
    source: str, declared: tuple[str, ...], function: str, vector: dict[str, object]
) -> EvaluationObservation:
    args = vector.get("args")
    kwargs = vector.get("kwargs")
    if not isinstance(args, list) or not isinstance(kwargs, dict) or len(args) + len(kwargs) > 8:
        raise Unsupported("VECTOR_ARGS_INVALID")
    clean_args = [bounded(value) for value in args]
    if any(type(key) is not str for key in kwargs):
        raise Unsupported("VECTOR_KWARG_KEY_INVALID")
    clean_kwargs = {key: bounded(value) for key, value in kwargs.items()}
    return evaluate_source(source, declared, function, clean_args, clean_kwargs)


def _matches(observation: EvaluationObservation, vector: dict[str, object]) -> bool | None:
    if observation.status == "unsupported":
        return None
    expected = vector.get("expected")
    if not isinstance(expected, dict) or len(expected) != 1:
        raise Unsupported("VECTOR_EXPECTATION_INVALID")
    if "raises" in expected:
        return observation.status == "raises" and observation.exception == expected["raises"]
    if "return" not in expected:
        raise Unsupported("VECTOR_EXPECTATION_INVALID")
    return observation.status == "return" and strict_equal(
        observation.value, bounded(expected["return"]), _tolerance(vector)
    )


def evaluate_required_paths(paths: list[str], present_paths: list[str]) -> CheckEvaluation:
    if not 1 <= len(paths) <= 16 or len(set(paths)) != len(paths):
        return CheckEvaluation(False, None, (), "REQUIRED_PATHS_INVALID")
    return CheckEvaluation(True, 2 if set(paths) - set(present_paths) else 0, ())


def observation_value(observation: EvaluationObservation) -> Value:
    return observation.value


def _tolerance(vector: dict[str, object]) -> float | None:
    value = vector.get("tolerance")
    if value is None:
        return None
    if type(value) is not float or not 0 <= value <= 1e-6:
        raise Unsupported("VECTOR_TOLERANCE_INVALID")
    return value
