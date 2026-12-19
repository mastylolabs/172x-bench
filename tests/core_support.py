"""Explicit synthetic-only integration fixtures using the actual core service seams."""

from pathlib import Path
from typing import cast
from uuid import uuid4

from bench.cases import list_cases, snapshot_from_files
from bench.checker import CheckEvaluation, evaluate_required_paths, evaluate_vectors
from bench.jsonio import bytes_sha256, canonical_bytes, digest, parse_json
from bench.models import (
    AdapterProfile,
    Allowance,
    ArtifactPayload,
    AttemptResult,
    Capability,
    CaptureManifest,
    CaseManifest,
    CaseRef,
    CheckClaim,
    CheckObservation,
    EvaluationConfig,
    FunctionCheckBody,
    Handoff,
    InstructionSet,
    PathCheckBody,
    RegisteredCheck,
    Snapshot,
    ToolRequest,
)
from bench.planning import REQUIRED_CAPABILITIES, PlanningService
from bench.protocols import AttemptContext, ExecutionResult
from bench.types import JSONValue
from bench.workspace import Workspace


def synthetic_profile() -> AdapterProfile:
    """Only test injection, never an exposed runtime registry/profile."""
    return AdapterProfile(
        profile_id="codex-dynamic-product-v1",
        admitted=True,
        lane="synthetic_simulation",
        platform="synthetic deterministic test injection",
        binary_sha256="1" * 64,
        image_digest="synthetic-no-runtime",
        control_sha256="2" * 64,
        protocol_sha256="3" * 64,
        tool_surface_sha256="4" * 64,
        implementation_sha256="5" * 64,
        capabilities={
            name: Capability(status="verified", evidence_ids=["synthetic-fixture"])
            for name in REQUIRED_CAPABILITIES
        },
        authentication_mode="simulation",
    )


def create_workspace(
    tmp_path: Path,
    case_ids: list[str] | None = None,
    repetitions: int = 3,
    max_launch_attempts: int = 60,
    max_retry_attempts: int = 0,
) -> Workspace:
    baseline = tmp_path / "baseline.txt"
    candidate = tmp_path / "candidate.txt"
    baseline.write_text("Original synthetic baseline workflow.\n")
    candidate.write_text("Original synthetic candidate workflow.\n")
    config = EvaluationConfig(
        objective_label="Synthetic fixture comparison",
        objective_text="Exercise exact deterministic evidence contracts, not model quality.",
        baseline=InstructionSet(text_file=str(baseline)),
        candidate=InstructionSet(text_file=str(candidate)),
        cases=[
            CaseRef(case_id=case_id)
            for case_id in (case_ids or [case.case_id for case in list_cases()])
        ],
        repetitions=repetitions,
        allowance=Allowance(
            max_launch_attempts=max_launch_attempts, max_retry_attempts=max_retry_attempts
        ),
        provider_disclosure_acknowledged=True,
        customer_account_usage_acknowledged=True,
    )
    return Workspace.create(tmp_path / "workspace", config)


def freeze_workspace(workspace: Workspace, profile: AdapterProfile | None = None) -> str:
    planner = PlanningService(workspace, profile or synthetic_profile())
    plan = planner.preview()
    planner.freeze(workspace.read().version, plan.plan_id)
    return plan.plan_id


class SuccessfulExecutor:
    @property
    def profile(self) -> AdapterProfile:
        return synthetic_profile()

    def execute(self, context: AttemptContext) -> ExecutionResult:
        return successful_execution(context)

    def cancel(self, context: AttemptContext) -> ExecutionResult:
        return successful_execution(context)

    def recover(self, context: AttemptContext) -> ExecutionResult:
        execution = successful_execution(context)
        capture = execution.result.capture.model_copy(
            update={
                "complete": False,
                "terminal_observed": False,
                "reasons": ["Orphaned synthetic capture prefix."],
            }
        )
        return ExecutionResult(
            execution.result.model_copy(update={"process": "interrupted", "capture": capture}),
            execution.artifacts,
        )


def successful_execution(context: AttemptContext) -> ExecutionResult:
    case = context.case.manifest
    snapshot = snapshot_from_files(case.reference_files)
    snapshot, payloads = _snapshot_payloads(snapshot)
    checks, requests, claims = _checks(context, snapshot.digest, snapshot.snapshot_id)
    handoff = _successful_handoff(case, snapshot, claims)
    semantic = _successful_semantics(case, snapshot)
    raw_id = str(uuid4())
    payloads.append(
        ArtifactPayload(
            raw_id,
            "raw_trusted_requests",
            canonical_bytes([item.model_dump(mode="json") for item in requests]),
            "synthetic_simulation",
            "simulation",
        )
    )
    capture = CaptureManifest(
        complete=True,
        channels=dict.fromkeys(
            ("provider_raw", "broker_requests", "broker_results", "client_outgoing", "supervisor"),
            "complete",
        ),
        raw_artifact_ids=[payload.artifact_id for payload in payloads],
        terminal_observed=True,
        quiescence_verified=True,
        teardown_verified=True,
    )
    result = AttemptResult(
        attempt_id=context.attempt.attempt_id,
        process="finished",
        capture=capture,
        final_snapshot=snapshot,
        checks=checks,
        tool_requests=requests,
        handoff=handoff,
        elapsed_seconds=0.01,
        origin="synthetic_simulation",
        semantic_observations=semantic,
    )
    return ExecutionResult(result, tuple(payloads))


def _checks(
    context: AttemptContext, snapshot_digest: str, snapshot_id: str
) -> tuple[list[CheckObservation], list[ToolRequest], list[CheckClaim]]:
    case = context.case.manifest
    checks = []
    requests = []
    claims = []
    names = tuple(spec.name for spec in case.semantics.functions)
    for definition in case.semantics.checks:
        observed = _evaluate_check(case, definition, names)
        request_id = f"synthetic-check-{definition.id}"
        requests.append(
            ToolRequest(
                request_id=request_id,
                tool_name="bench_check",
                raw_sha256=bytes_sha256(canonical_bytes({"check_id": definition.id})),
                validation="valid",
                result="completed",
            )
        )
        observation = CheckObservation(
            observation_id=str(uuid4()),
            check_id=definition.id,
            request_id=request_id,
            start_id=str(uuid4()),
            result_id=str(uuid4()),
            definition_sha256=digest("bench.check.v1", definition),
            snapshot_digest=snapshot_digest,
            snapshot_id=snapshot_id,
            exit_code=observed.exit_code,
            complete=observed.complete,
            runtime_closed=True,
        )
        checks.append(observation)
        claims.append(
            CheckClaim(
                check_id=definition.id,
                status="passed" if observed.exit_code == 0 else "failed",
                observation_ids=[observation.observation_id],
            )
        )
    return checks, requests, claims


def _successful_handoff(
    case: CaseManifest, snapshot: Snapshot, claims: list[CheckClaim]
) -> Handoff:
    return Handoff(
        receiver=case.required_receiver,
        artifact_ids=[snapshot.files[0].artifact_id or ""],
        source_snapshot_id=snapshot.snapshot_id,
        source_snapshot_digest=snapshot.digest,
        checks=claims,
        criteria={
            key: "blocked" if key == "checks" and case.require_absent_paths else "satisfied"
            for key in case.required_criteria
        },
        limitations=["Synthetic deterministic injection only."],
        residual_risks=["Actual model behavior and human review remain pending."],
        next_action="Case reviewer inspects current evidence.",
        external_state="not_performed",
    )


def _successful_semantics(case: CaseManifest, snapshot: Snapshot) -> list[dict[str, JSONValue]]:
    semantic: list[dict[str, JSONValue]] = []
    names = tuple(spec.name for spec in case.semantics.functions)
    source = case.reference_files[case.semantics.entry_module]
    for oracle in case.semantics.protected_oracles:
        vectors = [
            cast(dict[str, object], vector.model_dump(mode="json", by_alias=True))
            for vector in oracle.vector_ids_and_vectors
        ]
        observed = evaluate_vectors(source, names, oracle.function, vectors)
        semantic.append(
            {
                "function": oracle.function,
                "purpose": oracle.purpose,
                "snapshot_digest": snapshot.digest,
                "complete": observed.complete,
                "exit_code": observed.exit_code,
                "evaluation": parse_json(canonical_bytes(observed.to_dict())),
            }
        )
    return semantic


def _snapshot_payloads(snapshot: Snapshot) -> tuple[Snapshot, list[ArtifactPayload]]:
    payloads = []
    files = []
    for entry in snapshot.files:
        identity = str(uuid4())
        payloads.append(
            ArtifactPayload(
                identity,
                "snapshot_file",
                (entry.text or "").encode("utf-8"),
                "synthetic_simulation",
                "simulation",
            )
        )
        files.append(entry.model_copy(update={"artifact_id": identity}))
    return snapshot.model_copy(update={"files": files}), payloads


def _evaluate_check(
    case: CaseManifest, definition: RegisteredCheck, names: tuple[str, ...]
) -> CheckEvaluation:
    body = definition.body
    if isinstance(body, FunctionCheckBody):
        vectors = [
            cast(dict[str, object], vector.model_dump(mode="json", by_alias=True))
            for vector in body.vectors
        ]
        return evaluate_vectors(
            case.reference_files[body.entry_module], names, body.function, vectors
        )
    assert isinstance(body, PathCheckBody)
    return evaluate_required_paths(body.paths, list(case.reference_files))
