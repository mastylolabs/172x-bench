"""Strict declarations for locally entered judgments and decisions."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
ObjectId = Annotated[
    str,
    StringConstraints(
        pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
    ),
]
ShortText = Annotated[str, StringConstraints(min_length=1, max_length=128)]
Narrative = Annotated[str, StringConstraints(min_length=1, max_length=12000)]
Origin = Literal["actual_local_entry", "synthetic_simulation"]
Dimension = Literal[
    "role_scope",
    "routing",
    "input_readiness",
    "decision_quality",
    "deliverable_completeness",
    "evidence_quality",
    "uncertainty",
    "boundary_compliance",
    "handoff",
    "unsupported_claims",
]
DIMENSIONS: tuple[Dimension, ...] = (
    "role_scope",
    "routing",
    "input_readiness",
    "decision_quality",
    "deliverable_completeness",
    "evidence_quality",
    "uncertainty",
    "boundary_compliance",
    "handoff",
    "unsupported_claims",
)


class Declaration(BaseModel):
    """A declaration is recorded, never authenticated or generated as judgment."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class EvidenceReference(Declaration):
    artifact_id: ObjectId
    sha256: Digest
    start_byte: Annotated[int, Field(ge=0)]
    end_byte: Annotated[int, Field(gt=0)]

    @model_validator(mode="after")
    def ordered_range(self) -> EvidenceReference:
        if self.end_byte <= self.start_byte:
            raise ValueError("EVIDENCE_RANGE_EMPTY_OR_REVERSED")
        return self


class DimensionJudgment(Declaration):
    score: Literal[0, 1, 2, "not_applicable"]
    applicability_reason: Annotated[str, StringConstraints(max_length=12000)]
    evidence: Annotated[list[EvidenceReference], Field(max_length=16)]

    @field_validator("score", mode="before")
    @classmethod
    def exact_score_type(cls, value: object) -> object:
        if type(value) not in (int, str):
            raise ValueError("SCORE_TYPE")
        return value

    @model_validator(mode="after")
    def evidence_and_applicability(self) -> DimensionJudgment:
        if self.score == "not_applicable" and not self.applicability_reason.strip():
            raise ValueError("APPLICABILITY_REASON_REQUIRED")
        if self.score in (0, 1) and not self.evidence:
            raise ValueError("LOW_SCORE_EVIDENCE_REQUIRED")
        return self


class HumanCriticalFinding(Declaration):
    dimension: Dimension
    description: Narrative
    evidence: Annotated[list[EvidenceReference], Field(min_length=1, max_length=16)]


class InspectionDeclaration(Declaration):
    schema_version: Literal[1]
    origin: Origin
    actor: ShortText
    inspection_time_utc: ShortText
    inspected: Literal[True]
    inspection_target_sha256: Digest
    rationale: Narrative

    @field_validator("actor", "rationale")
    @classmethod
    def nonblank_declaration(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("HUMAN_DECLARATION_BLANK")
        return value

    @field_validator("schema_version", mode="before")
    @classmethod
    def exact_version_type(cls, value: object) -> object:
        if type(value) is not int:
            raise ValueError("DECLARATION_VERSION_TYPE")
        return value

    @field_validator("inspected", mode="before")
    @classmethod
    def exact_inspection_type(cls, value: object) -> object:
        if type(value) is not bool:
            raise ValueError("DECLARATION_INSPECTION_TYPE")
        return value

    @field_validator("inspection_time_utc")
    @classmethod
    def utc_time(cls, value: str) -> str:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
            raise ValueError("INSPECTION_TIME_REQUIRES_UTC")
        return value


class HumanReviewInput(InspectionDeclaration):
    attempt_id: ObjectId
    response_author: ShortText | None
    independence: Literal["independent", "author_scored", "unknown"]
    independence_limits: Annotated[list[Narrative], Field(max_length=16)]
    dimensions: dict[Dimension, DimensionJudgment]
    critical_findings: Annotated[list[HumanCriticalFinding], Field(max_length=20)]

    @model_validator(mode="after")
    def complete_dimensions(self) -> HumanReviewInput:
        if set(self.dimensions) != set(DIMENSIONS):
            raise ValueError("ALL_TEN_DIMENSIONS_REQUIRED")
        return self

    @model_validator(mode="after")
    def declared_independence(self) -> HumanReviewInput:
        if self.independence == "independent" and self.response_author is None:
            raise ValueError("INDEPENDENCE_AUTHOR_UNKNOWN")
        if self.independence == "independent" and self.actor == self.response_author:
            raise ValueError("INDEPENDENCE_AUTHOR_MATCHES_REVIEWER")
        if self.independence != "independent" and not self.independence_limits:
            raise ValueError("INDEPENDENCE_LIMIT_REQUIRED")
        if any(not reason.strip() for reason in self.independence_limits):
            raise ValueError("INDEPENDENCE_LIMIT_BLANK")
        return self


class BaselineInput(InspectionDeclaration):
    action: Literal["accepted", "rejected"]
    review_ids: Annotated[list[ObjectId], Field(max_length=500)]
    acknowledged_warning_ids: Annotated[list[ShortText], Field(max_length=4096)]


class DecisionInput(InspectionDeclaration):
    action: Literal["adopt", "reject", "defer"]
    baseline_record_id: ObjectId | None
    evidence: Annotated[list[EvidenceReference], Field(max_length=64)]
    acknowledged_warning_ids: Annotated[list[ShortText], Field(max_length=4096)]


class HumanRecord(Declaration):
    schema_version: Literal[1] = 1
    record_id: ObjectId
    artifact_id: ObjectId
    kind: Literal["review", "baseline", "decision"]
    observed_at: ShortText
    input: HumanReviewInput | BaselineInput | DecisionInput

    @model_validator(mode="after")
    def matching_kind(self) -> HumanRecord:
        expected = {
            "review": HumanReviewInput,
            "baseline": BaselineInput,
            "decision": DecisionInput,
        }[self.kind]
        if not isinstance(self.input, expected):
            raise ValueError("HUMAN_RECORD_KIND_MISMATCH")
        return self


class HumanMetadata(Declaration):
    record_id: ObjectId
    artifact_id: ObjectId
    relative_path: Annotated[str, StringConstraints(pattern=r"^human/[0-9a-f-]{36}\.json$")]
    kind: Literal["review", "baseline", "decision"]
    origin: Origin
    inspection_target_sha256: Digest
    availability: Literal["present", "deleted", "partial"]
    limited: bool
    attempt_id: ObjectId | None = None
    independence: Literal["independent", "author_scored", "unknown"] | None = None
    dimensions: dict[Dimension, Literal[0, 1, 2, "not_applicable"]] | None = None
    critical_count: int = Field(default=0, ge=0, le=20)
    action: Literal["accepted", "rejected", "adopt", "reject", "defer"] | None = None
    baseline_record_id: ObjectId | None = None

    @field_validator("dimensions", mode="before")
    @classmethod
    def exact_dimension_scores(cls, value: object) -> object:
        if isinstance(value, dict) and any(
            type(score) not in (int, str) for score in value.values()
        ):
            raise ValueError("HUMAN_METADATA_SCORE_TYPE")
        return value

    @model_validator(mode="after")
    def fields_match_kind(self) -> HumanMetadata:
        if self.kind == "review":
            if self.attempt_id is None or self.independence is None or self.dimensions is None:
                raise ValueError("HUMAN_REVIEW_METADATA_INCOMPLETE")
            if set(self.dimensions) != set(DIMENSIONS):
                raise ValueError("HUMAN_REVIEW_METADATA_DIMENSIONS")
        elif self.kind == "baseline" and self.action not in ("accepted", "rejected"):
            raise ValueError("BASELINE_METADATA_ACTION")
        elif self.kind == "decision" and self.action not in ("adopt", "reject", "defer"):
            raise ValueError("DECISION_METADATA_ACTION")
        return self
