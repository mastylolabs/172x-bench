"""Positive local disclosure: private bytes enter only through exact explicit selection."""

import re
from collections.abc import Callable
from datetime import UTC, datetime
from typing import cast

from bench.delivery_models import DeliveryProjection, ExportSelection
from bench.exceptions import BenchError, ConflictError
from bench.jsonio import bytes_sha256, canonical_bytes, digest
from bench.models import Artifact, AttemptResult, WorkspaceState
from bench.types import JSONObject, JSONValue
from bench.workspace import Workspace

PROJECTION_LIMIT = 16 * 1024 * 1024
ReadBytes = Callable[[str, int], bytes]


def source_fingerprint(state: WorkspaceState) -> str:
    return digest(
        "bench.export-source.v1",
        state,
        exclude=("version", "owned_files", "owned_directories", "pending"),
    )


def structural_identity(state: WorkspaceState) -> JSONObject:
    plan = state.frozen_plan
    result: JSONObject = {
        "workspace_id": state.workspace_id,
        "plan_id": None,
        "comparison_key": None,
        "case_manifest_sha256": {},
        "context_sha256": {},
        "config_sha256": None,
        "input_inventory_sha256": None,
        "profile_id": state.config.adapter_profile_id,
        "profile_admitted": False,
        "profile_implementation_sha256": None,
        "binary_sha256": None,
        "control_sha256": None,
        "protocol_sha256": None,
        "tool_surface_sha256": None,
        "source_fingerprint": source_fingerprint(state),
        "active_attempt_id": state.active_attempt_id,
        "pending_operations": [
            {
                "pending_id": item.pending_id,
                "kind": item.kind,
                "base_version": item.base_version,
                "reserved_version": item.reserved_version,
                "phase": item.phase,
            }
            for item in state.pending
        ],
    }
    if plan is None:
        return result
    result.update(
        {
            "plan_id": plan.plan_id,
            "comparison_key": plan.comparison_key,
            "case_manifest_sha256": cast(JSONValue, dict(plan.case_manifest_sha256)),
            "context_sha256": cast(JSONValue, dict(plan.context_sha256)),
            "config_sha256": plan.config_sha256,
            "input_inventory_sha256": plan.input_inventory_sha256,
            "profile_id": plan.profile.profile_id,
            "profile_admitted": plan.profile.admitted,
            "profile_implementation_sha256": plan.profile.implementation_sha256,
            "binary_sha256": plan.profile.binary_sha256,
            "control_sha256": plan.profile.control_sha256,
            "protocol_sha256": plan.profile.protocol_sha256,
            "tool_surface_sha256": plan.profile.tool_surface_sha256,
        }
    )
    return result


def evidence_inventory(state: WorkspaceState) -> list[JSONValue]:
    return [
        cast(
            JSONValue,
            {
                "artifact_id": item.artifact_id,
                "sha256": item.sha256,
                "byte_length": item.byte_length,
                "availability": item.availability,
                "attempt_id": item.attempt_id,
                "plan_id": item.plan_id,
                "origin": item.origin,
                "content_trust": item.content_trust,
                "derivative_of": item.derivative_of,
            },
        )
        for item in state.artifacts
    ]


def allowance_projection(state: WorkspaceState, read_bytes: ReadBytes) -> JSONObject:
    allowance = state.config.allowance
    usage: list[JSONValue] = []
    for attempt in state.attempts:
        result = _result(state, attempt.result_artifact_id, read_bytes)
        usage.append(
            {
                "attempt_id": attempt.attempt_id,
                "tokens": result.usage_tokens if result else None,
                "elapsed_seconds": result.elapsed_seconds if result else None,
                "monetary_amount": _monetary_amount(result),
                "price_status": _price_status(result),
            }
        )
    return {
        "max_launch_attempts": allowance.max_launch_attempts,
        "max_retry_attempts": allowance.max_retry_attempts,
        "consumed_launches": state.consumed_launches,
        "consumed_retries": state.consumed_retries,
        "remaining_launches": allowance.max_launch_attempts - state.consumed_launches,
        "remaining_retries": allowance.max_retry_attempts - state.consumed_retries,
        "per_attempt_wall_seconds": allowance.per_attempt_wall_seconds,
        "batch_wall_seconds": allowance.batch_wall_seconds,
        "cost_estimate": None,
        "cost_status": "Cost estimate unavailable",
        "reported_usage_status": "Reported usage unavailable" if not usage else "per_attempt",
        "provider_stop": "Upstream work and charges after local stop unknown.",
        "usage": usage,
    }


def _monetary_amount(result: AttemptResult | None) -> str | None:
    if result is None or result.monetary_amount is None:
        return None
    if re.fullmatch(r"(0|[1-9][0-9]{0,8})(\.[0-9]{1,6})?", result.monetary_amount):
        return result.monetary_amount
    return None


def _price_status(result: AttemptResult | None) -> str:
    if result is None or result.monetary_amount is None:
        return "unavailable"
    return "reported_unverified" if _monetary_amount(result) is not None else "invalid_unavailable"


def _result(
    state: WorkspaceState, artifact_id: str | None, read_bytes: ReadBytes
) -> AttemptResult | None:
    if artifact_id is None:
        return None
    item = artifact_by_id(state, artifact_id)
    if item.availability != "present":
        return None
    from bench.jsonio import validate_model

    data = read_bytes(item.relative_path, item.byte_length)
    if bytes_sha256(data) != item.sha256:
        raise BenchError("RESULT_INTEGRITY_INVALID", item.artifact_id)
    return validate_model(data, AttemptResult, 67108864)


def artifact_by_id(state: WorkspaceState, artifact_id: str) -> Artifact:
    matches = [item for item in state.artifacts if item.artifact_id == artifact_id]
    if len(matches) != 1:
        raise BenchError("ARTIFACT_ID_UNKNOWN", artifact_id)
    return matches[0]


def read_artifact(state: WorkspaceState, artifact_id: str, read_bytes: ReadBytes) -> bytes:
    item = artifact_by_id(state, artifact_id)
    if item.availability != "present":
        raise BenchError("ARTIFACT_UNAVAILABLE", artifact_id)
    data = read_bytes(item.relative_path, item.byte_length)
    if len(data) != item.byte_length or bytes_sha256(data) != item.sha256:
        raise BenchError("ARTIFACT_INTEGRITY_INVALID", artifact_id)
    return data


def _validate_selection(state: WorkspaceState, selection: ExportSelection) -> None:
    attempts = {item.attempt_id for item in state.attempts}
    evidence = {item.artifact_id for item in state.artifacts}
    human = {
        str(item.get("record_id"))
        for item in [*state.human_reviews, *state.baselines, *state.decisions]
    }
    _validate_groups(selection, attempts, evidence, human)
    _validate_hashes(state, selection)
    _validate_section_scopes(selection)


def _validate_groups(
    selection: ExportSelection, attempts: set[str], evidence: set[str], human: set[str]
) -> None:
    groups = (
        (selection.attempt_ids, attempts),
        (selection.human_record_ids, human),
        (selection.evidence_ids, evidence),
        (selection.raw_artifact_ids, evidence),
    )
    for selected, available in groups:
        if not set(selected) <= available:
            raise BenchError("SELECTION_ID_UNKNOWN")


def _validate_hashes(state: WorkspaceState, selection: ExportSelection) -> None:
    for item in selection.excerpts:
        artifact = artifact_by_id(state, item.artifact_id)
        if artifact.sha256 != item.sha256:
            raise BenchError("SELECTION_ARTIFACT_HASH_MISMATCH", item.artifact_id)
    for derivative in selection.derivatives:
        artifact = artifact_by_id(state, derivative.artifact_id)
        if artifact.sha256 != derivative.sha256:
            raise BenchError("SELECTION_ARTIFACT_HASH_MISMATCH", derivative.artifact_id)


def _validate_section_scopes(selection: ExportSelection) -> None:
    if "handoffs" in selection.sections and not selection.attempt_ids:
        raise BenchError("HANDOFF_ATTEMPT_SELECTION_REQUIRED")
    if "human_details" in selection.sections and not selection.human_record_ids:
        raise BenchError("HUMAN_RECORD_SELECTION_REQUIRED")


def selected_data(
    state: WorkspaceState, selection: ExportSelection, read_bytes: ReadBytes
) -> JSONObject:
    _validate_selection(state, selection)
    result: JSONObject = {}
    if "objective" in selection.sections:
        result["objective"] = {
            "label": state.config.objective_label,
            "text": state.config.objective_text,
        }
    if "case_tasks" in selection.sections:
        result["case_tasks"] = [
            {"case_id": case.case_id, "task": case.task} for case in state.cases
        ]
    if "case_labels" in selection.sections:
        result["case_labels"] = [
            {"case_id": case.case_id, "title": case.title} for case in state.cases
        ]
    if "human_details" in selection.sections:
        result["human_details"] = _selected_humans(state, selection, read_bytes)
    if "handoffs" in selection.sections:
        result["handoffs"] = _selected_handoffs(state, selection, read_bytes)
    result["excerpts"] = _selected_excerpts(state, selection, read_bytes)
    result["evidence_details"] = [
        item.model_dump(mode="json")
        for item in state.artifacts
        if item.artifact_id in selection.evidence_ids
    ]
    return result


def _selected_humans(
    state: WorkspaceState, selection: ExportSelection, read_bytes: ReadBytes
) -> list[JSONValue]:
    from bench.human_models import HumanRecord
    from bench.jsonio import validate_model

    records = [*state.human_reviews, *state.baselines, *state.decisions]
    rows: list[JSONValue] = []
    for record in records:
        if record.get("record_id") not in selection.human_record_ids:
            continue
        artifact_id = record.get("artifact_id")
        if not isinstance(artifact_id, str):
            raise BenchError("HUMAN_RECORD_ARTIFACT_UNAVAILABLE")
        data = read_artifact(state, artifact_id, read_bytes)
        entered = validate_model(data, HumanRecord)
        rows.append(entered.model_dump(mode="json"))
    return rows


def _selected_handoffs(
    state: WorkspaceState, selection: ExportSelection, read_bytes: ReadBytes
) -> list[JSONValue]:
    rows: list[JSONValue] = []
    for attempt in state.attempts:
        if attempt.attempt_id not in selection.attempt_ids:
            continue
        observed = _result(state, attempt.result_artifact_id, read_bytes)
        rows.append(
            {
                "attempt_id": attempt.attempt_id,
                "handoff": observed.handoff.model_dump(mode="json")
                if observed and observed.handoff
                else None,
                "authority": "Agent claim",
            }
        )
    return rows


def _selected_excerpts(
    state: WorkspaceState, selection: ExportSelection, read_bytes: ReadBytes
) -> list[JSONValue]:
    rows: list[JSONValue] = []
    for excerpt in selection.excerpts:
        data = read_artifact(state, excerpt.artifact_id, read_bytes)
        if excerpt.end_byte > len(data):
            raise BenchError("EXCERPT_RANGE_OUTSIDE_ARTIFACT", excerpt.artifact_id)
        try:
            text = data[excerpt.start_byte : excerpt.end_byte].decode("utf-8")
        except UnicodeError as exc:
            raise BenchError("EXCERPT_UTF8_BOUNDARY_INVALID", excerpt.artifact_id) from exc
        rows.append(
            {
                "artifact_id": excerpt.artifact_id,
                "sha256": excerpt.sha256,
                "start_byte": excerpt.start_byte,
                "end_byte": excerpt.end_byte,
                "text": text,
                "authority": "Quoted evidence data",
            }
        )
    return rows


def make_projection(
    state: WorkspaceState,
    comparison: JSONObject,
    human: JSONObject,
    read_bytes: ReadBytes,
    selection: ExportSelection | None = None,
    *,
    bundle_id: str | None = None,
    observation_time: str | None = None,
) -> DeliveryProjection:
    identity = structural_identity(state)
    payload = {
        "schema_version": 1,
        "workspace_id": state.workspace_id,
        "plan_id": state.frozen_plan.plan_id if state.frozen_plan else None,
        "state_version": state.version,
        "identity": identity,
        "comparison": comparison,
        "human": human,
        "allowance": allowance_projection(state, read_bytes),
        "provenance": {"evidence": evidence_inventory(state)},
        "cleanup": {"state": state.cleanup_state, "invalidated_ids": state.invalidated_ids},
    }
    projection_hash = digest("bench.delivery-preview.v1", payload)
    if selection is not None and selection.projection_sha256 != projection_hash:
        raise ConflictError("EXPORT_PROJECTION_STALE")
    chosen = selected_data(state, selection, read_bytes) if selection is not None else {}
    payload.update(
        projection_sha256=projection_hash,
        bundle_id=bundle_id,
        observation_time_utc=observation_time or datetime.now(UTC).isoformat(),
        evidence_lane=state.frozen_plan.profile.lane if state.frozen_plan else "not_started",
        selected_data=chosen,
        disclosure=_disclosure(state, selection),
    )
    projection = DeliveryProjection.model_validate(payload)
    if len(canonical_bytes(projection)) > PROJECTION_LIMIT:
        raise BenchError("DELIVERY_PROJECTION_TOO_LARGE")
    return projection


def _disclosure(state: WorkspaceState, selection: ExportSelection | None) -> JSONObject:
    choice = selection or ExportSelection(projection_sha256="0" * 64)
    sections = choice.sections
    human_selected = len(choice.human_record_ids)
    humans = len(state.human_reviews) + len(state.baselines) + len(state.decisions)
    return {
        "selected_sections": cast(JSONValue, list(sections)),
        "selected_attempt_ids": cast(JSONValue, list(choice.attempt_ids)),
        "selected_human_record_ids": cast(JSONValue, list(choice.human_record_ids)),
        "selected_evidence_ids": cast(JSONValue, list(choice.evidence_ids)),
        "raw_artifact_ids": cast(JSONValue, list(choice.raw_artifact_ids)),
        "objective": "selected" if "objective" in sections else "withheld",
        "case_task_count_withheld": 0 if "case_tasks" in sections else len(state.cases),
        "case_label_count_withheld": 0 if "case_labels" in sections else len(state.cases),
        "human_narrative_count_withheld": humans - human_selected
        if "human_details" in sections
        else humans,
        "raw_count_withheld": len(state.artifacts) - len(choice.raw_artifact_ids),
        "limits": [
            "Local export; no Bench upload.",
            "Selected private raw bytes may contain sensitive data.",
            "Export complete does not imply evaluation acceptance.",
            "Historical exports retain original facts, not current availability.",
            "Original caller sources are not written by Bench.",
            "Authentication and original private source paths are withheld.",
        ],
    }


def workspace_projection(
    workspace: Workspace,
    selection: ExportSelection | None = None,
    *,
    state: WorkspaceState | None = None,
    bundle_id: str | None = None,
    observation_time: str | None = None,
) -> DeliveryProjection:
    from bench.comparison import comparison_projection, human_projection

    current = state if state is not None else workspace.read()
    return make_projection(
        current,
        comparison_projection(current, workspace),
        human_projection(current),
        workspace.read_bytes,
        selection,
        bundle_id=bundle_id,
        observation_time=observation_time,
    )
