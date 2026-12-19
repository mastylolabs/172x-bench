"""Read-only previews and identity-confirmed frozen schedules."""

import sys
import unicodedata
from typing import cast
from uuid import uuid4

from bench.capacity import require_launch_capacity
from bench.cases import validate_case
from bench.exceptions import BenchError
from bench.jsonio import bytes_sha256, canonical_bytes, digest
from bench.models import AdapterProfile, FrozenPlan, LogicalSlot, PendingOperation, WorkspaceState
from bench.types import JSONValue
from bench.workspace import Workspace

REQUIRED_CAPABILITIES = frozenset(
    {
        "remote_only",
        "denied_mock_attempts",
        "registered_check_results",
        "patch_snapshot",
        "raw_trace",
        "terminal_integrity",
        "cancel_reap",
        "builtin_host_execution_absent",
        "outside_task_journal",
        "isolated_helper_snapshot",
    }
)


class PlanningService:
    def __init__(self, workspace: Workspace, profile: AdapterProfile) -> None:
        self.workspace = workspace
        self.profile = profile

    def preview(self) -> FrozenPlan:
        return build_preview(self.workspace.read(), self.profile)

    def freeze(self, expect_version: int, confirm_plan: str) -> FrozenPlan:
        with self.workspace.mutation(expect_version) as transaction:
            state = transaction.state
            _require_admission(state, self.profile)
            if state.active_attempt_id is not None or state.pending:
                raise BenchError("WORKSPACE_PENDING_RECOVERY_REQUIRED")
            preview = build_preview(state, self.profile)
            if preview.plan_id != confirm_plan:
                raise BenchError("PLAN_CONFIRMATION_MISMATCH")
            if state.frozen_plan is not None and state.attempts:
                raise BenchError("FROZEN_PLAN_HAS_ATTEMPTS")
            frozen = preview.model_copy(update={"frozen_state_version": state.version + 2})
            forecast = state.model_copy(update={"frozen_plan": frozen})
            transaction.ensure_capacity(forecast, len(frozen.schedule) * 131072 + 8192)
            require_launch_capacity(forecast, len(frozen.schedule))
            identity = str(uuid4())
            path = f"inputs/{identity}"
            raw = canonical_bytes(frozen)
            pending = PendingOperation(
                pending_id=str(uuid4()),
                kind="freeze",
                base_version=state.version,
                reserved_version=state.version + 1,
                subject_id=frozen.plan_id,
                phase="reserved",
                payload={
                    "plan": cast(JSONValue, frozen.model_dump(mode="json")),
                    "file_intents": [
                        {
                            "relative_path": path,
                            "byte_length": len(raw),
                            "sha256": bytes_sha256(raw),
                        }
                    ],
                },
            )
            transaction.write_model(f"pending/{pending.pending_id}.json", pending)
            reserved = transaction.commit(state.model_copy(update={"pending": [pending]}))
        self.recover(reserved.version)
        return frozen

    def recover(self, expect_version: int) -> WorkspaceState:
        from bench.grading import _publish_intended_model

        with self.workspace.mutation(expect_version) as transaction:
            state = transaction.state
            pending = next((item for item in state.pending if item.kind == "freeze"), None)
            if pending is None:
                return state
            frozen, path = _frozen_intent(pending)
            if build_preview(state, frozen.profile).plan_id != frozen.plan_id:
                raise BenchError("PENDING_FREEZE_STALE")
            _publish_intended_model(transaction, path, frozen)
            return transaction.commit(
                state.model_copy(
                    update={
                        "frozen_plan": frozen,
                        "pending": [
                            item for item in state.pending if item.pending_id != pending.pending_id
                        ],
                    }
                )
            )


def build_preview(state: WorkspaceState, profile: AdapterProfile) -> FrozenPlan:
    if not state.cases:
        raise BenchError("WORKSPACE_RETIRED")
    config = state.config
    if profile.profile_id != config.adapter_profile_id:
        raise BenchError("PROFILE_ID_MISMATCH")
    cases = [validate_case(case) for case in state.cases]
    case_hashes = {case.manifest.case_id: case.manifest_sha256 for case in cases}
    context_hashes = {
        case.manifest.case_id: digest("bench.context.v1", case.context) for case in cases
    }
    input_inventory = _input_inventory(state)
    config_hash = digest("bench.config.v1", config)
    inventory_hash = digest("bench.inputs.v1", input_inventory)
    slots = _schedule_rows(state)
    shared = _shared_dimensions(state, profile, case_hashes, context_hashes)
    plan_projection = {
        **shared,
        "config_sha256": config_hash,
        "input_inventory_sha256": inventory_hash,
        "schedule": slots,
    }
    plan_id = digest("bench.plan.v1", plan_projection)
    schedule = [LogicalSlot.model_validate({"plan_id": plan_id, **slot}) for slot in slots]
    return FrozenPlan(
        plan_id=plan_id,
        comparison_key=digest("bench.comparison.v1", shared),
        preview_state_version=state.version,
        config_sha256=config_hash,
        input_inventory_sha256=inventory_hash,
        case_manifest_sha256=case_hashes,
        context_sha256=context_hashes,
        profile=profile,
        configured_model_id=config.configured_model_id,
        configured_reasoning_setting=config.configured_reasoning_setting,
        allowance=config.allowance,
        schedule=schedule,
        host_python=sys.version.split()[0],
        host_unicode=unicodedata.unidata_version,
        cost_unavailable_reasons=config.allowance.unavailable_reasons,
    )


def _require_admission(state: WorkspaceState, profile: AdapterProfile) -> None:
    _require_model_control(state, profile)
    if not profile.admitted:
        raise BenchError("PROFILE_NOT_ADMITTED", profile.profile_id)
    unverified = [
        name
        for name in REQUIRED_CAPABILITIES
        if name not in profile.capabilities or profile.capabilities[name].status != "verified"
    ]
    if unverified:
        raise BenchError("PROFILE_CAPABILITY_UNVERIFIED", sorted(unverified)[0])
    _require_limits(state, profile)
    if (
        not state.config.provider_disclosure_acknowledged
        or not state.config.customer_account_usage_acknowledged
    ):
        raise BenchError("DISCLOSURE_ACKNOWLEDGEMENT_REQUIRED")
    if len(canonical_bytes(profile)) > 1048576:
        raise BenchError("PROFILE_TOO_LARGE")


def _require_model_control(state: WorkspaceState, profile: AdapterProfile) -> None:
    if profile.lane == "actual" and state.config.configured_model_id != "gpt-6.1-sol":
        raise BenchError("MODEL_CONTROL_UNSUPPORTED")


def _require_limits(state: WorkspaceState, profile: AdapterProfile) -> None:
    allowance = state.config.allowance
    if allowance.per_attempt_wall_seconds != profile.wall_seconds:
        raise BenchError("WALL_BOUND_UNSUPPORTED")
    caps = {
        "hard_money": allowance.hard_money_cap,
        "hard_token": allowance.hard_token_cap,
        "hard_provider_requests": allowance.hard_provider_request_cap,
    }
    for name, cap in caps.items():
        if cap is not None and (
            name not in profile.capabilities or profile.capabilities[name].status != "verified"
        ):
            raise BenchError("CAP_UNENFORCEABLE", name)


def _input_inventory(state: WorkspaceState) -> list[dict[str, object]]:
    return [
        {
            "artifact_id": artifact.artifact_id,
            "kind": artifact.kind,
            "sha256": artifact.sha256,
            "byte_length": artifact.byte_length,
        }
        for artifact in state.artifacts
        if artifact.kind.startswith(("input:", "reference:", "approved:", "case:"))
    ]


def _schedule_rows(state: WorkspaceState) -> list[dict[str, object]]:
    return [
        {"case_id": case.case_id, "side": side, "rep_index": repetition}
        for case in state.cases
        for repetition in range(1, state.config.repetitions + 1)
        for side in ("baseline", "candidate")
    ]


def _frozen_intent(pending: PendingOperation) -> tuple[FrozenPlan, str]:
    frozen = FrozenPlan.model_validate(pending.payload.get("plan"))
    rows = pending.payload.get("file_intents")
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        raise BenchError("PENDING_FREEZE_INVENTORY_INVALID")
    path = rows[0].get("relative_path")
    if not isinstance(path, str) or frozen.plan_id != pending.subject_id:
        raise BenchError("PENDING_FREEZE_IDENTITY_MISMATCH")
    return frozen, path


def _shared_dimensions(
    state: WorkspaceState,
    profile: AdapterProfile,
    case_hashes: dict[str, str],
    context_hashes: dict[str, str],
) -> dict[str, object]:
    config = state.config
    return {
        "case_manifest_sha256": case_hashes,
        "context_sha256": context_hashes,
        "profile": profile.model_dump(mode="json"),
        "configured_model_id": config.configured_model_id,
        "configured_reasoning_setting": config.configured_reasoning_setting,
        "host_python": sys.version.split()[0],
        "host_unicode": unicodedata.unidata_version,
        "allowance": config.allowance.model_dump(mode="json"),
        "provider_disclosure_acknowledged": config.provider_disclosure_acknowledged,
        "customer_account_usage_acknowledged": config.customer_account_usage_acknowledged,
    }
