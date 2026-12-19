"""Strict positive disclosure inputs and the shared local delivery projection."""

from typing import Annotated, Literal, Self

from pydantic import Field, model_validator

from bench.models import StrictModel
from bench.types import Hash, JSONObject, RecordID

Section = Literal["objective", "case_tasks", "case_labels", "human_details", "handoffs"]


class SelectedExcerpt(StrictModel):
    artifact_id: RecordID
    sha256: Hash
    start_byte: Annotated[int, Field(ge=0)]
    end_byte: Annotated[int, Field(gt=0)]

    @model_validator(mode="after")
    def ordered(self) -> Self:
        if self.end_byte <= self.start_byte or self.end_byte - self.start_byte > 65536:
            raise ValueError("EXCERPT_RANGE_INVALID")
        return self


class Redaction(StrictModel):
    start_byte: Annotated[int, Field(ge=0)]
    end_byte: Annotated[int, Field(gt=0)]
    replacement: Annotated[str, Field(max_length=65536)]

    @model_validator(mode="after")
    def ordered(self) -> Self:
        if self.end_byte <= self.start_byte:
            raise ValueError("REDACTION_RANGE_INVALID")
        return self


class SelectedDerivative(StrictModel):
    artifact_id: RecordID
    sha256: Hash
    redactions: list[Redaction] = Field(min_length=1, max_length=64)


class ExportSelection(StrictModel):
    schema_version: Literal[1] = 1
    projection_sha256: Hash
    sections: list[Section] = Field(default_factory=list, max_length=5)
    attempt_ids: list[RecordID] = Field(default_factory=list, max_length=500)
    human_record_ids: list[RecordID] = Field(default_factory=list, max_length=1500)
    evidence_ids: list[RecordID] = Field(default_factory=list, max_length=8192)
    excerpts: list[SelectedExcerpt] = Field(default_factory=list, max_length=128)
    raw_artifact_ids: list[RecordID] = Field(default_factory=list, max_length=128)
    derivatives: list[SelectedDerivative] = Field(default_factory=list, max_length=64)

    @model_validator(mode="after")
    def unique_inventory(self) -> Self:
        for values in (
            self.sections,
            self.attempt_ids,
            self.human_record_ids,
            self.evidence_ids,
            self.raw_artifact_ids,
        ):
            if len(values) != len(set(values)):
                raise ValueError("SELECTION_DUPLICATE_ID")
        derivative_ids = [item.artifact_id for item in self.derivatives]
        if len(derivative_ids) != len(set(derivative_ids)):
            raise ValueError("SELECTION_DUPLICATE_DERIVATIVE")
        return self


class DeliveryProjection(StrictModel):
    schema_version: Literal[1] = 1
    projection_sha256: Hash
    bundle_id: RecordID | None
    workspace_id: RecordID
    plan_id: Hash | None
    state_version: Annotated[int, Field(ge=0)]
    observation_time_utc: str
    command_outcome: Literal["fulfilled"] = "fulfilled"
    evidence_lane: Literal["actual", "synthetic_simulation", "not_started"]
    identity: JSONObject
    comparison: JSONObject
    human: JSONObject
    allowance: JSONObject
    provenance: JSONObject
    selected_data: JSONObject
    disclosure: JSONObject
    cleanup: JSONObject


class BundleFile(StrictModel):
    name: Annotated[
        str,
        Field(
            pattern=r"^(report\.md|comparison\.json|manifest\.json|complete|raw/[0-9a-f-]{36}|derived/[0-9a-f-]{36})$"
        ),
    ]
    byte_length: Annotated[int, Field(ge=0, le=67108864)]
    sha256: Hash


class ExportRecord(StrictModel):
    schema_version: Literal[1] = 1
    export_id: RecordID
    bundle_sha256: Hash
    projection_sha256: Hash
    plan_id: Hash | None
    frozen_state_version: Annotated[int, Field(ge=0)]
    observation_time_utc: str
    selection_sha256: Hash
    files: list[BundleFile]
    status: Literal["complete"] = "complete"
    acceptance: Literal["not_implied"] = "not_implied"
    original_sources: Literal["not_written_by_bench"] = "not_written_by_bench"
