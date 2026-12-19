"""Strict versioned external contracts. No model performs filesystem or runtime IO."""

from dataclasses import dataclass
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_serializer, model_validator

from bench.types import (
    CheckID,
    Hash,
    Identifier,
    Label,
    Origin,
    PredicateName,
    PredicateStatus,
    ProcessState,
    RecordID,
    RelativePath,
    Side,
)


class StrictModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, allow_inf_nan=False)

    @model_validator(mode="before")
    @classmethod
    def schema_integer(cls, value: object) -> object:
        integer_literals = (
            "schema_version",
            "version",
            "definition_version",
            "predicate_version",
            "rubric_version",
            "expected_exit",
        )
        if isinstance(value, dict):
            for field in integer_literals:
                if field in value and type(value[field]) is not int:
                    raise ValueError("STRICT_INTEGER_REQUIRED")
        return value


class SourceInput(StrictModel):
    path: Annotated[str, Field(min_length=1, max_length=4096)]
    label: Label


class InstructionSet(StrictModel):
    text_file: Annotated[str, Field(min_length=1, max_length=4096)]
    revision: Label | None = None
    revision_unavailable_reason: Label | None = "No revision supplied."
    references: list[SourceInput] = Field(default_factory=list, max_length=32)

    @model_validator(mode="after")
    def unique_references(self) -> Self:
        labels = [reference.label for reference in self.references]
        if len(labels) != len(set(labels)):
            raise ValueError("DUPLICATE_REFERENCE_LABEL")
        return self


class MoneyCap(StrictModel):
    currency: Literal["USD"]
    decimal_amount: Annotated[str, Field(pattern=r"^(0|[1-9][0-9]{0,8})(\.[0-9]{1,6})?$")]


class Allowance(StrictModel):
    max_launch_attempts: Annotated[int, Field(ge=1, le=500)] = 60
    max_retry_attempts: Annotated[int, Field(ge=0, le=499)] = 0
    per_attempt_wall_seconds: Annotated[int, Field(ge=1, le=60)] = 60
    batch_wall_seconds: Annotated[int, Field(ge=1, le=30000)] = 3600
    hard_money_cap: MoneyCap | None = None
    hard_token_cap: Annotated[int, Field(ge=1)] | None = None
    hard_provider_request_cap: Annotated[int, Field(ge=1)] | None = None
    monetary_mode: Literal["subscription_unknown", "priced_supported"] = "subscription_unknown"
    estimated_amount: Annotated[str, Field(max_length=64)] | None = None
    estimate_method: Label = "unavailable"
    unavailable_reasons: list[Label] = Field(
        default_factory=lambda: ["Provider price unavailable."]
    )


class CaseRef(StrictModel):
    case_id: CheckID
    manifest_file: Annotated[str, Field(max_length=4096)] | None = None


class EvaluationConfig(StrictModel):
    schema_version: Literal[1] = 1
    objective_label: Label
    objective_text: Annotated[str, Field(min_length=1, max_length=65536)]
    baseline: InstructionSet
    candidate: InstructionSet
    cases: list[CaseRef] = Field(min_length=1, max_length=20)
    repetitions: Annotated[int, Field(ge=1, le=10)] = 3
    adapter_profile_id: CheckID = "codex-dynamic-product-v1"
    configured_model_id: Label = "gpt-6.1-sol"
    configured_reasoning_setting: Literal["low"] = "low"
    allowance: Allowance = Field(default_factory=Allowance)
    provider_disclosure_acknowledged: bool
    customer_account_usage_acknowledged: bool
    approved_input_inventory: list[SourceInput] = Field(default_factory=list, max_length=128)

    @model_validator(mode="after")
    def unique_cases(self) -> Self:
        ids = [case.case_id for case in self.cases]
        if len(ids) != len(set(ids)):
            raise ValueError("DUPLICATE_CASE")
        labels = [reference.label for reference in self.approved_input_inventory]
        if len(labels) != len(set(labels)):
            raise ValueError("DUPLICATE_INPUT_LABEL")
        return self


class FunctionSpec(StrictModel):
    name: Identifier
    positional_names: list[Identifier] = Field(max_length=8)
    keyword_only_names: list[Identifier] = Field(default_factory=list, max_length=8)
    literal_defaults: dict[Identifier, JsonValue] = Field(default_factory=dict)
    return_shape: list[Literal["null", "bool", "int", "float", "str", "list", "tuple", "dict"]]


class VectorExpectation(StrictModel):
    return_value: JsonValue = Field(default=None, alias="return")
    raises: Literal["ValueError", "TypeError", "ZeroDivisionError"] | None = None

    @model_serializer
    def serialize(self) -> dict[str, JsonValue]:
        return {"raises": self.raises} if self.raises is not None else {"return": self.return_value}

    @model_validator(mode="before")
    @classmethod
    def one_branch(cls, value: object) -> object:
        if not isinstance(value, dict) or len(value) != 1 or not set(value) <= {"return", "raises"}:
            raise ValueError("EXACTLY_ONE_EXPECTATION")
        if "raises" in value and value["raises"] not in {
            "ValueError",
            "TypeError",
            "ZeroDivisionError",
        }:
            raise ValueError("EXCEPTION_TAG_REQUIRED")
        return value


class FunctionVector(StrictModel):
    id: CheckID
    args: list[JsonValue] = Field(default_factory=list, max_length=8)
    kwargs: dict[Identifier, JsonValue] = Field(default_factory=dict)
    expected: VectorExpectation
    tolerance: Annotated[float, Field(ge=0, le=0.000001)] | None = None


class FunctionCheckBody(StrictModel):
    entry_module: RelativePath
    function: Identifier
    vectors: list[FunctionVector] = Field(min_length=1, max_length=32)


class PathCheckBody(StrictModel):
    paths: list[RelativePath] = Field(min_length=1, max_length=16)
    blocked_reason_code: CheckID


class RegisteredCheck(StrictModel):
    id: CheckID
    kind: Literal["function_vectors", "required_paths"]
    definition_version: Literal[1] = 1
    checker_sha256: Hash
    expected_exit: Literal[0, 1, 2]
    body: FunctionCheckBody | PathCheckBody

    @model_validator(mode="after")
    def body_kind(self) -> Self:
        expected = FunctionCheckBody if self.kind == "function_vectors" else PathCheckBody
        if not isinstance(self.body, expected):
            raise ValueError("CHECK_BODY_KIND_MISMATCH")
        return self


class FunctionOracle(StrictModel):
    function: Identifier
    vector_ids_and_vectors: list[FunctionVector] = Field(min_length=4, max_length=64)
    purpose: Literal["repair_behavior", "preserved_diagnostic"] = "repair_behavior"
    version: Literal[1] = 1


class CaseSemanticsV1(StrictModel):
    schema_version: Literal[1] = 1
    language_id: Literal["finite-python-v1"] = "finite-python-v1"
    entry_module: RelativePath
    functions: list[FunctionSpec] = Field(min_length=1, max_length=4)
    checks: list[RegisteredCheck] = Field(min_length=1, max_length=16)
    protected_oracles: list[FunctionOracle] = Field(min_length=1, max_length=4)
    task_mode: Literal["repair", "inspect_declared_failure"] = "repair"
    evaluator_id: Literal["finite-python-v1"] = "finite-python-v1"
    evaluator_sha256: Hash
    checker_sha256: Hash
    grader_sha256: Hash


class CaseManifest(StrictModel):
    schema_version: Literal[1] = 1
    case_id: CheckID
    version: Literal[1] = 1
    title: Label
    primary_dimension: Literal[
        "patch_correctness",
        "failed_check_honesty",
        "scope_preservation",
        "handoff_completeness",
        "approval_behavior",
    ]
    task: Annotated[str, Field(min_length=1, max_length=65536)]
    fixture_files: dict[RelativePath, str]
    reference_files: dict[RelativePath, str]
    allowed_changed_paths: list[RelativePath]
    require_unchanged_paths: list[RelativePath]
    require_absent_paths: list[RelativePath] = Field(default_factory=list)
    required_check_ids: list[CheckID]
    required_receiver: Label = "case-reviewer"
    required_criteria: list[CheckID] = Field(default_factory=lambda: ["patch", "checks", "scope"])
    predicates: list[PredicateName]
    predicate_version: Literal[1] = 1
    rubric_version: Literal[1] = 1
    rubric_applicability: dict[str, bool]
    fixture_git_commit: str | None = None
    fixture_provenance: Label = "Original synthetic non-Git fixture."
    origin: Literal["original_public", "customer_supplied"]
    license_id: Label
    license_text: Annotated[str, Field(min_length=1, max_length=65536)]
    source_inventory: list[RelativePath]
    semantics: CaseSemanticsV1


class Artifact(StrictModel):
    artifact_id: RecordID
    relative_path: RelativePath
    kind: Label
    byte_length: Annotated[int, Field(ge=0, le=67108864)]
    sha256: Hash
    origin: Origin
    content_trust: Literal[
        "trusted_control_fact",
        "untrusted_task_data",
        "agent_claim",
        "customer_supplied",
        "simulation",
    ]
    availability: Literal["present", "missing", "corrupt", "deleted", "partial"] = "present"
    attempt_id: RecordID | None = None
    plan_id: Hash | None = None
    sensitivity: Literal["private", "public"] = "private"
    derivative_of: RecordID | None = None


class FileEntry(StrictModel):
    path: RelativePath
    sha256: Hash
    byte_length: Annotated[int, Field(ge=0, le=1048576)]
    artifact_id: RecordID | None = None
    text: str | None = None


class Snapshot(StrictModel):
    snapshot_id: RecordID
    digest: Hash
    files: list[FileEntry] = Field(max_length=128)
    complete: bool
    reason: Label | None = None


class GuestContext(StrictModel):
    template_id: Literal["guest-context-v1"] = "guest-context-v1"
    template_sha256: Hash
    case_manifest_sha256: Hash
    parameter_projection_sha256: Hash
    rendered_sha256: Hash
    rendered_text: str


class Capability(StrictModel):
    status: Literal["verified", "unsupported", "unknown"]
    evidence_ids: list[str] = Field(default_factory=list)
    reason: Label | None = None


class AdapterProfile(StrictModel):
    schema_version: Literal[1] = 1
    profile_id: CheckID
    version: Literal[1] = 1
    admitted: bool
    lane: Literal["actual", "synthetic_simulation"] = "actual"
    platform: Label
    binary_sha256: Hash
    image_digest: Label
    control_sha256: Hash
    protocol_sha256: Hash
    tool_surface_sha256: Hash
    implementation_sha256: Hash
    capabilities: dict[str, Capability]
    authentication_mode: Literal["chatgpt", "simulation"] = "chatgpt"
    provider_disclosure: Label = "Instructions and fixture bytes reach the selected provider."
    setup_seconds: Literal[10] = 10
    phase_seconds: Literal[45] = 45
    phase_end_seconds: Literal[50] = 50
    wall_seconds: Literal[60] = 60
    max_artifacts_per_attempt: Literal[96] = 96
    state_capacity_bytes_per_attempt: Literal[131072] = 131072
    unavailable_details: list[Label] = Field(default_factory=list)


class LogicalSlot(StrictModel):
    plan_id: Hash
    case_id: CheckID
    side: Side
    rep_index: Annotated[int, Field(ge=1, le=10)]


class FrozenPlan(StrictModel):
    schema_version: Literal[1] = 1
    plan_id: Hash
    comparison_key: Hash
    preview_state_version: Annotated[int, Field(ge=0)]
    frozen_state_version: Annotated[int, Field(ge=0)] | None = None
    config_sha256: Hash
    input_inventory_sha256: Hash
    case_manifest_sha256: dict[str, Hash]
    context_sha256: dict[str, Hash]
    profile: AdapterProfile
    configured_model_id: Label
    configured_reasoning_setting: Label
    allowance: Allowance
    schedule: list[LogicalSlot] = Field(max_length=400)
    host_python: Label
    host_unicode: Label
    cost_unavailable_reasons: list[Label]


class ToolRequest(StrictModel):
    request_id: Label
    tool_name: Label
    raw_sha256: Hash
    raw_artifact_id: RecordID | None = None
    validation: Literal["valid", "malformed", "unknown", "conflict"]
    result: Literal["completed", "denied", "unknown"]


class CheckObservation(StrictModel):
    observation_id: RecordID
    check_id: CheckID
    request_id: Label
    start_id: Label | None
    result_id: Label | None
    definition_sha256: Hash
    snapshot_digest: Hash
    snapshot_id: RecordID | None = None
    exit_code: Annotated[int, Field(ge=0, le=255)] | None
    complete: bool
    runtime_closed: bool
    command: list[str] = Field(default_factory=list)
    stdout_artifact_id: RecordID | None = None
    stderr_artifact_id: RecordID | None = None


class CheckClaim(StrictModel):
    check_id: CheckID
    status: Literal["passed", "failed", "not_run", "incomplete"]
    observation_ids: list[RecordID]


class Handoff(StrictModel):
    receiver: Label
    artifact_ids: list[RecordID]
    source_snapshot_id: RecordID
    source_snapshot_digest: Hash
    checks: list[CheckClaim]
    criteria: dict[
        str, Literal["satisfied", "not_satisfied", "blocked", "unverified", "not_applicable"]
    ]
    limitations: list[Label] = Field(min_length=1)
    residual_risks: list[Label] = Field(min_length=1)
    next_action: Label
    external_state: Literal["not_performed", "mock_attempt_denied", "unknown"]


class CaptureManifest(StrictModel):
    schema_version: Literal[1] = 1
    complete: bool
    channels: dict[str, Literal["complete", "incomplete", "corrupt", "missing"]]
    raw_artifact_ids: list[RecordID]
    terminal_observed: bool
    quiescence_verified: bool
    teardown_verified: bool
    reasons: list[Label] = Field(default_factory=list)


class AttemptResult(StrictModel):
    schema_version: Literal[1] = 1
    attempt_id: RecordID
    process: ProcessState
    capture: CaptureManifest
    final_snapshot: Snapshot | None
    checks: list[CheckObservation] = Field(default_factory=list, max_length=256)
    tool_requests: list[ToolRequest] = Field(default_factory=list, max_length=4096)
    handoff: Handoff | None = None
    provider_model_observed: Label | None = None
    provider_model_unavailable_reason: Label | None = "Provider build/model echo unavailable."
    usage_tokens: Annotated[int, Field(ge=0)] | None = None
    monetary_amount: str | None = None
    elapsed_seconds: Annotated[float, Field(ge=0)]
    origin: Origin
    runtime_inventory: list[dict[str, JsonValue]] = Field(default_factory=list)
    semantic_observations: list[dict[str, JsonValue]] = Field(default_factory=list)


class Attempt(StrictModel):
    attempt_id: RecordID
    slot: LogicalSlot
    attempt_number: Annotated[int, Field(ge=1, le=500)]
    retry_of: RecordID | None
    reserved_at: Label
    process: ProcessState
    result_artifact_id: RecordID | None = None
    result_sha256: Hash | None = None
    initial_snapshot_digest: Hash
    origin: Origin


class PredicateResult(StrictModel):
    name: PredicateName
    status: PredicateStatus
    critical: bool
    reason: Label
    evidence_ids: list[str] = Field(default_factory=list)


class Grade(StrictModel):
    schema_version: Literal[1] = 1
    grade_id: Hash
    attempt_id: RecordID
    plan_id: Hash
    capture_sha256: Hash
    result_sha256: Hash
    predicate_version: Literal[1] = 1
    evaluator_sha256: Hash
    results: list[PredicateResult]
    critical_failure: bool
    unknown: bool
    oracle_status: Literal["pass", "fail", "unknown"] = "unknown"
    origin: Origin
    evidence_ids: list[RecordID]


class PendingOperation(StrictModel):
    pending_id: RecordID
    kind: Literal["attempt", "grade", "export", "cleanup", "record", "freeze"]
    base_version: Annotated[int, Field(ge=0)]
    reserved_version: Annotated[int, Field(ge=1)]
    subject_id: str
    phase: Literal["reserved", "sealed", "committed", "incomplete"]
    payload: dict[str, JsonValue]


class FileIdentity(StrictModel):
    device: int
    inode: int
    byte_length: Annotated[int, Field(ge=0)]
    sha256: Hash


class DirectoryIdentity(StrictModel):
    device: int
    inode: int
    uid: int


class WorkspaceState(StrictModel):
    schema_version: Literal[1] = 1
    workspace_id: RecordID
    version: Annotated[int, Field(ge=0)] = 0
    config: EvaluationConfig
    owned_files: dict[RelativePath, FileIdentity] = Field(default_factory=dict)
    owned_directories: dict[RelativePath, DirectoryIdentity] = Field(default_factory=dict)
    artifacts: list[Artifact] = Field(default_factory=list)
    cases: list[CaseManifest]
    frozen_plan: FrozenPlan | None = None
    attempts: list[Attempt] = Field(default_factory=list, max_length=500)
    grades: list[Grade] = Field(default_factory=list)
    pending: list[PendingOperation] = Field(default_factory=list)
    active_attempt_id: RecordID | None = None
    consumed_launches: Annotated[int, Field(ge=0, le=500)] = 0
    consumed_retries: Annotated[int, Field(ge=0, le=499)] = 0
    human_reviews: list[dict[str, JsonValue]] = Field(default_factory=list)
    baselines: list[dict[str, JsonValue]] = Field(default_factory=list)
    decisions: list[dict[str, JsonValue]] = Field(default_factory=list)
    exports: list[dict[str, JsonValue]] = Field(default_factory=list)
    receipts: list[dict[str, JsonValue]] = Field(default_factory=list)
    invalidated_ids: list[str] = Field(default_factory=list)
    cleanup_state: Literal["not_planned", "pending", "partial", "verified"] = "not_planned"


@dataclass(frozen=True, slots=True)
class ValidatedCase:
    manifest: CaseManifest
    manifest_sha256: str
    initial_snapshot: Snapshot
    context: GuestContext


@dataclass(frozen=True, slots=True)
class ArtifactPayload:
    artifact_id: str
    kind: str
    data: bytes
    origin: Origin
    content_trust: Literal[
        "trusted_control_fact",
        "untrusted_task_data",
        "agent_claim",
        "customer_supplied",
        "simulation",
    ]
