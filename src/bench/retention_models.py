"""Finite, identity-bound local retention declarations and observations."""

from typing import Literal

from pydantic import Field, model_validator

from bench.models import FileIdentity, StrictModel
from bench.types import Hash, RecordID, RelativePath


class CleanupSelection(StrictModel):
    artifact_ids: list[RecordID] = Field(default_factory=list, max_length=4096)
    export_ids: list[RecordID] = Field(default_factory=list, max_length=1500)
    human_record_ids: list[RecordID] = Field(default_factory=list, max_length=1500)
    whole_workspace: bool = False

    @model_validator(mode="after")
    def nonempty_unique(self) -> "CleanupSelection":
        groups = (self.artifact_ids, self.export_ids, self.human_record_ids)
        if not self.whole_workspace and not any(groups):
            raise ValueError("CLEANUP_SELECTION_EMPTY")
        if self.whole_workspace and any(groups):
            raise ValueError("WHOLE_WORKSPACE_SELECTION_EXCLUSIVE")
        if any(len(group) != len(set(group)) for group in groups):
            raise ValueError("CLEANUP_SELECTION_DUPLICATE")
        return self


class CleanupTarget(StrictModel):
    relative_path: RelativePath
    identity: FileIdentity


class CleanupPlan(StrictModel):
    plan_id: Hash
    workspace_id: RecordID
    base_version: int = Field(ge=0)
    root_device: int
    root_inode: int
    selection: CleanupSelection
    remove: list[CleanupTarget] = Field(max_length=10000)
    retain: list[CleanupTarget] = Field(max_length=10000)
    invalidated_ids: list[str] = Field(max_length=10000)
    control_sha256: Hash
    active_attempt_id: None = None


class CleanupRow(StrictModel):
    relative_path: RelativePath
    status: Literal[
        "removed",
        "already_absent_verified",
        "retained_verified",
        "failed",
        "not_attempted",
        "drift_refused",
    ]
    observed_at: str = Field(min_length=1, max_length=128)
    reason: str = Field(min_length=1, max_length=256)


class CleanupReceipt(StrictModel):
    receipt_id: RecordID
    plan_id: Hash
    workspace_id: RecordID
    observed_at: str = Field(min_length=1, max_length=128)
    rows: list[CleanupRow]
    pending: bool
    limitations: list[str]


class CleanupVerification(StrictModel):
    receipt_id: RecordID
    plan_id: Hash
    workspace_id: RecordID
    observed_at: str = Field(min_length=1, max_length=128)
    rows: list[CleanupRow]
    verified: bool
    limitations: list[str]
