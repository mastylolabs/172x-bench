"""Append-only, evidence-bound local declarations; no automatic human judgments."""

from datetime import UTC, datetime
from typing import cast
from uuid import uuid4

from bench.comparison import (
    accepted_baseline,
    baseline_target,
    comparison_warnings,
    decision_target,
    review_current,
    review_target,
)
from bench.comparison_axes import plan_axis
from bench.exceptions import BenchError
from bench.human_models import (
    BaselineInput,
    DecisionInput,
    EvidenceReference,
    HumanMetadata,
    HumanRecord,
    HumanReviewInput,
)
from bench.jsonio import bytes_sha256, canonical_bytes
from bench.models import Artifact, PendingOperation, WorkspaceState
from bench.types import JSONObject
from bench.workspace import Workspace


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _evidence(
    state: WorkspaceState, references: list[EvidenceReference], attempt_id: str | None = None
) -> None:
    by_id = {artifact.artifact_id: artifact for artifact in state.artifacts}
    for reference in references:
        artifact = by_id.get(reference.artifact_id)
        if (
            artifact is None
            or artifact.availability != "present"
            or artifact.sha256 != reference.sha256
            or reference.end_byte > artifact.byte_length
            or reference.artifact_id in state.invalidated_ids
        ):
            raise BenchError("HUMAN_EVIDENCE_UNAVAILABLE", reference.artifact_id)
        if attempt_id and artifact.attempt_id != attempt_id:
            raise BenchError("HUMAN_EVIDENCE_ATTEMPT_MISMATCH", reference.artifact_id)


def _review_validation(state: WorkspaceState, review: HumanReviewInput) -> None:
    _require_current_plan(state)
    if review.inspection_target_sha256 != review_target(state, review.attempt_id):
        raise BenchError("HUMAN_INSPECTION_STALE", review.attempt_id)
    attempt = next(a for a in state.attempts if a.attempt_id == review.attempt_id)
    _inspectable_result(state, attempt.result_artifact_id, review.attempt_id)
    case = next(c for c in state.cases if c.case_id == attempt.slot.case_id)
    for dimension, judgment in review.dimensions.items():
        applicable = case.rubric_applicability.get(dimension, True)
        if applicable == (judgment.score == "not_applicable"):
            raise BenchError("RUBRIC_APPLICABILITY_MISMATCH", review.attempt_id)
        _evidence(state, judgment.evidence, review.attempt_id)
    for finding in review.critical_findings:
        _evidence(state, finding.evidence, review.attempt_id)
    _review_origin(attempt.origin, review.origin, review.attempt_id)


def _review_origin(attempt_origin: str, review_origin: str, attempt_id: str) -> None:
    if attempt_origin == "synthetic_simulation" and review_origin != "synthetic_simulation":
        raise BenchError("SIMULATED_ATTEMPT_REQUIRES_SIMULATED_REVIEW", attempt_id)


def _inspectable_result(state: WorkspaceState, artifact_id: str | None, attempt_id: str) -> None:
    if not any(
        a.artifact_id == artifact_id and a.availability == "present" for a in state.artifacts
    ):
        raise BenchError("HUMAN_INSPECTION_RESULT_UNAVAILABLE", attempt_id)


def _acknowledged(state: WorkspaceState, acknowledged: list[str], side: str | None) -> bool:
    warnings = comparison_warnings(state, side)
    required = {str(item["warning_id"]) for item in warnings}
    if not required <= set(acknowledged):
        raise BenchError("HUMAN_WARNING_ACKNOWLEDGMENT_REQUIRED")
    if set(acknowledged) - required:
        raise BenchError("HUMAN_WARNING_ACKNOWLEDGMENT_UNKNOWN")
    return bool(warnings)


def _baseline_validation(state: WorkspaceState, declaration: BaselineInput) -> bool:
    _require_current_plan(state)
    if declaration.inspection_target_sha256 != baseline_target(state):
        raise BenchError("BASELINE_INSPECTION_STALE")
    _action_origin(state, declaration.origin, "baseline")
    reviews = {str(r.get("record_id")): r for r in state.human_reviews}
    for record_id in declaration.review_ids:
        record = reviews.get(record_id)
        if record is None or not review_current(state, record):
            raise BenchError("BASELINE_REVIEW_STALE_OR_UNKNOWN", record_id)
        attempt = next(a for a in state.attempts if a.attempt_id == record.get("attempt_id"))
        if attempt.slot.side != "baseline":
            raise BenchError("BASELINE_REVIEW_SIDE_MISMATCH", record_id)
    return _acknowledged(state, declaration.acknowledged_warning_ids, "baseline")


def _decision_validation(state: WorkspaceState, declaration: DecisionInput) -> bool:
    if declaration.action != "defer":
        _require_current_plan(state)
    if declaration.inspection_target_sha256 != decision_target(state):
        raise BenchError("DECISION_INSPECTION_STALE")
    _action_origin(state, declaration.origin, None)
    baseline = accepted_baseline(state)
    if declaration.action != "defer" and baseline is None:
        raise BenchError("CURRENT_ACCEPTED_BASELINE_REQUIRED")
    expected = baseline.get("record_id") if baseline else None
    if declaration.baseline_record_id != expected:
        raise BenchError("DECISION_BASELINE_MISMATCH")
    _evidence(state, declaration.evidence)
    return _acknowledged(state, declaration.acknowledged_warning_ids, None)


def _require_current_plan(state: WorkspaceState) -> None:
    if plan_axis(state) != "frozen":
        raise BenchError("FROZEN_COMPARISON_STALE")


def _action_origin(state: WorkspaceState, origin: str, side: str | None) -> None:
    plan_id = state.frozen_plan.plan_id if state.frozen_plan else None
    attempts = [
        a
        for a in state.attempts
        if a.slot.plan_id == plan_id and (side is None or a.slot.side == side)
    ]
    if (
        any(a.origin == "synthetic_simulation" for a in attempts)
        and origin != "synthetic_simulation"
    ):
        raise BenchError("SIMULATED_COMPARISON_REQUIRES_SIMULATED_DECLARATION")


def _metadata(record: HumanRecord, limited: bool) -> JSONObject:
    declaration = record.input
    result: JSONObject = {
        "record_id": record.record_id,
        "artifact_id": record.artifact_id,
        "relative_path": f"human/{record.record_id}.json",
        "kind": record.kind,
        "origin": declaration.origin,
        "inspection_target_sha256": declaration.inspection_target_sha256,
        "availability": "present",
        "limited": limited,
    }
    if isinstance(declaration, HumanReviewInput):
        result.update(
            {
                "attempt_id": declaration.attempt_id,
                "independence": declaration.independence,
                "dimensions": {
                    name: judgment.score for name, judgment in declaration.dimensions.items()
                },
                "critical_count": len(declaration.critical_findings),
            }
        )
    else:
        result["action"] = declaration.action
    if isinstance(declaration, DecisionInput):
        result["baseline_record_id"] = declaration.baseline_record_id
    return cast(JSONObject, HumanMetadata.model_validate(result).model_dump(mode="json"))


def _append_record(
    state: WorkspaceState,
    record: HumanRecord,
    metadata: JSONObject,
    artifact: Artifact,
    pending_id: str,
) -> WorkspaceState:
    field = {"review": "human_reviews", "baseline": "baselines", "decision": "decisions"}[
        record.kind
    ]
    previous = cast(list[JSONObject], getattr(state, field))
    return state.model_copy(
        update={
            field: [*previous, metadata],
            "artifacts": [*state.artifacts, artifact],
            "pending": [p for p in state.pending if p.pending_id != pending_id],
        }
    )


class HumanService:
    def __init__(self, workspace: Workspace):
        self.workspace = workspace

    def record_review(self, review: HumanReviewInput, expect_version: int) -> HumanRecord:
        return self._record(review, "review", expect_version)

    def record_baseline(self, baseline: BaselineInput, expect_version: int) -> HumanRecord:
        return self._record(baseline, "baseline", expect_version)

    def record_decision(self, decision: DecisionInput, expect_version: int) -> HumanRecord:
        return self._record(decision, "decision", expect_version)

    def _record(
        self,
        declaration: HumanReviewInput | BaselineInput | DecisionInput,
        kind: str,
        expect_version: int,
    ) -> HumanRecord:
        if kind not in ("review", "baseline", "decision"):
            raise BenchError("HUMAN_RECORD_KIND_UNKNOWN")
        declaration = type(declaration).model_validate(declaration.model_dump(mode="json"))
        record = HumanRecord.model_validate(
            {
                "record_id": str(uuid4()),
                "artifact_id": str(uuid4()),
                "kind": kind,
                "observed_at": _utc_now(),
                "input": declaration,
            }
        )
        data = canonical_bytes(record)
        relative = f"human/{record.record_id}.json"
        with self.workspace.mutation(expect_version) as transaction:
            state = transaction.state
            if state.active_attempt_id or state.pending:
                raise BenchError("HUMAN_RECORD_REQUIRES_IDLE_WORKSPACE")
            limited = self._validate(state, declaration)
            metadata = _metadata(record, limited)
            pending = PendingOperation(
                pending_id=str(uuid4()),
                kind="record",
                base_version=state.version,
                reserved_version=state.version + 1,
                subject_id=record.record_id,
                phase="reserved",
                payload={
                    "record": cast(JSONObject, record.model_dump(mode="json")),
                    "metadata": metadata,
                    "file_intents": [
                        {
                            "relative_path": relative,
                            "byte_length": len(data),
                            "sha256": bytes_sha256(data),
                        }
                    ],
                },
            )
            transaction.write_model(f"pending/{pending.pending_id}.json", pending)
            transaction.commit(state.model_copy(update={"pending": [pending]}))
        self._finish(pending, expect_version + 1)
        return record

    @staticmethod
    def _validate(
        state: WorkspaceState, declaration: HumanReviewInput | BaselineInput | DecisionInput
    ) -> bool:
        if isinstance(declaration, HumanReviewInput):
            _review_validation(state, declaration)
            return declaration.independence != "independent"
        if isinstance(declaration, BaselineInput):
            return _baseline_validation(state, declaration)
        return _decision_validation(state, declaration)

    def _finish(self, pending: PendingOperation, expect_version: int) -> WorkspaceState:
        record = HumanRecord.model_validate(pending.payload["record"])
        metadata = pending.payload["metadata"]
        if not isinstance(metadata, dict):
            raise BenchError("HUMAN_PENDING_INVALID")
        data = canonical_bytes(record)
        relative = f"human/{record.record_id}.json"
        with self.workspace.mutation(expect_version) as transaction:
            state = transaction.state
            if pending not in state.pending:
                raise BenchError("HUMAN_PENDING_NOT_CURRENT")
            self._validate(state, record.input)
            if relative in transaction.owned_files:
                raise BenchError("HUMAN_RECORD_ALREADY_OWNED")
            artifact = Artifact(
                artifact_id=record.artifact_id,
                relative_path=relative,
                kind=f"human_{record.kind}",
                byte_length=len(data),
                sha256=bytes_sha256(data),
                origin="synthetic_simulation"
                if record.input.origin == "synthetic_simulation"
                else "customer_supplied",
                content_trust="simulation"
                if record.input.origin == "synthetic_simulation"
                else "customer_supplied",
            )
            next_state = _append_record(state, record, metadata, artifact, pending.pending_id)
            transaction.ensure_capacity(next_state, 512)
            try:
                transaction.adopt_pending_file(relative)
            except FileNotFoundError:
                transaction.write_bytes(relative, data)
            return transaction.commit(next_state)

    def recover(self, expect_version: int) -> WorkspaceState:
        state = self.workspace.read()
        records = [p for p in state.pending if p.kind == "record"]
        if len(records) != 1 or len(state.pending) != 1:
            raise BenchError("HUMAN_RECOVERY_PENDING_NOT_UNIQUE")
        return self._finish(records[0], expect_version)
