"""Conservative typed omission when a result would exceed its sealing reserve."""

from bench.exceptions import BenchError
from bench.jsonio import canonical_bytes
from bench.models import AttemptResult
from bench.runtime.capture_pack import RESULT_BYTE_LIMIT


def bounded_result(result: AttemptResult) -> AttemptResult:
    if _size(result) <= RESULT_BYTE_LIMIT:
        return result
    capture = result.capture.model_copy(
        update={
            "complete": False,
            "reasons": [*result.capture.reasons, "RESULT_SERIALIZATION_BOUND"],
        }
    )
    snapshot = result.final_snapshot
    if snapshot is not None:
        snapshot = snapshot.model_copy(
            update={
                "complete": False,
                "reason": "RESULT_SERIALIZATION_BOUND",
                "files": [item.model_copy(update={"text": None}) for item in snapshot.files],
            }
        )
    bounded = result.model_copy(
        update={
            "capture": capture,
            "final_snapshot": snapshot,
            "semantic_observations": [],
            "handoff": None,
        }
    )
    if _size(bounded) > RESULT_BYTE_LIMIT:
        raise BenchError("RESULT_SERIALIZATION_BOUND_UNRESOLVED")
    return bounded


def _size(result: AttemptResult) -> int:
    return len(canonical_bytes(result.model_dump(mode="json", by_alias=True)))
