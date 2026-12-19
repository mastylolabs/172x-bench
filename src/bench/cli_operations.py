"""Explicit lazy CLI service consumption and bounded public outcomes."""

import base64
import json
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

import typer
from pydantic import BaseModel, ValidationError

from bench.exceptions import BenchError
from bench.jsonio import bytes_sha256, canonical_bytes, load_model, parse_json
from bench.models import EvaluationConfig, FrozenPlan
from bench.presentation import safe_error, terminal_json
from bench.types import JSONObject, uuid4_id
from bench.workspace import Workspace

if TYPE_CHECKING:
    from bench.planning import PlanningService
    from bench.runner import RunService

Arguments = dict[str, object]
Operation = Callable[[Arguments], JSONObject]


def _path(arguments: Arguments, key: str) -> Path:
    value = arguments[key]
    if not isinstance(value, Path):
        raise BenchError("INPUT_PATH_REQUIRED", key)
    return value


def _text(arguments: Arguments, key: str) -> str:
    value = arguments[key]
    if not isinstance(value, str):
        raise BenchError("INPUT_ID_REQUIRED", key)
    return value


def _id(arguments: Arguments, key: str) -> str:
    return uuid4_id(_text(arguments, key))


def _version(arguments: Arguments) -> int:
    value = arguments["expect_version"]
    if type(value) is not int or value < 0:
        raise BenchError("EXPECTED_VERSION_INVALID")
    return value


def _workspace(arguments: Arguments) -> Workspace:
    return Workspace(_path(arguments, "workspace"))


def _json(value: object) -> JSONObject:
    parsed = parse_json(canonical_bytes(value), 16 * 1024 * 1024)
    if not isinstance(parsed, dict):
        raise BenchError("COMMAND_RESULT_OBJECT_REQUIRED")
    return parsed


def _cases_list(_arguments: Arguments) -> JSONObject:
    from bench.cases import list_cases
    from bench.jsonio import digest

    return {
        "cases": [
            {
                "case_id": case.case_id,
                "version": case.version,
                "primary_dimension": case.primary_dimension,
                "origin": case.origin,
                "manifest_sha256": digest("bench.case.v1", case),
                "license_id": case.license_id,
                "semantics": case.semantics.language_id,
                "limits": "Synthetic fixture; finite semantics; no model-quality evidence.",
            }
            for case in list_cases()
        ]
    }


def _cases_show(arguments: Arguments) -> JSONObject:
    from bench.cases import get_case

    case = get_case(_text(arguments, "case_id"))
    return {
        "case_id": case.case_id,
        "version": case.version,
        "title": case.title,
        "primary_dimension": case.primary_dimension,
        "task": case.task,
        "allowed_changed_paths": list(case.allowed_changed_paths),
        "required_check_ids": list(case.required_check_ids),
        "required_receiver": case.required_receiver,
        "origin": case.origin,
        "license_id": case.license_id,
        "language_id": case.semantics.language_id,
        "protected_expectations": "Not part of model-visible task context.",
        "limits": "Existing declared file edits only; no additions/deletions/imports/dependencies.",
    }


def _doctor(arguments: Arguments) -> JSONObject:
    from bench.adapters.registry import doctor, get_profile

    get_profile(_text(arguments, "profile_id"))
    return doctor()


def _init(arguments: Arguments) -> JSONObject:
    config = load_model(_path(arguments, "config_file"), EvaluationConfig)
    workspace = Workspace.create(_path(arguments, "workspace"), config)
    return _status_for(workspace)


def _planning(arguments: Arguments) -> tuple[Workspace, "PlanningService"]:
    from bench.adapters.registry import get_profile
    from bench.planning import PlanningService

    workspace = _workspace(arguments)
    state = workspace.read()
    return workspace, PlanningService(workspace, get_profile(state.config.adapter_profile_id))


def _public_plan(plan: FrozenPlan) -> JSONObject:
    return {
        "plan_id": plan.plan_id,
        "comparison_key": plan.comparison_key,
        "preview_state_version": plan.preview_state_version,
        "frozen_state_version": plan.frozen_state_version,
        "profile_id": plan.profile.profile_id,
        "admission": "admitted" if plan.profile.admitted else "NOT_ADMITTED",
        "evidence_lane": plan.profile.lane,
        "schedule": [item.model_dump(mode="json") for item in plan.schedule],
        "scheduled_runs": len(plan.schedule),
        "config_sha256": plan.config_sha256,
        "input_inventory_sha256": plan.input_inventory_sha256,
        "case_manifest_sha256": _json(plan.case_manifest_sha256),
        "context_sha256": _json(plan.context_sha256),
        "max_launch_attempts": plan.allowance.max_launch_attempts,
        "max_retry_attempts": plan.allowance.max_retry_attempts,
        "per_attempt_wall_seconds": plan.allowance.per_attempt_wall_seconds,
        "batch_wall_seconds": plan.allowance.batch_wall_seconds,
        "cost_estimate": None,
        "cost_status": "Cost estimate unavailable",
        "provider_disclosure": "Instructions and fixture bytes reach the selected provider.",
        "human_review": "Human review pending",
        "baseline": "Baseline unaccepted",
        "adoption": "Decision pending",
    }


def _plan(arguments: Arguments) -> JSONObject:
    _, service = _planning(arguments)
    return _public_plan(service.preview())


def _freeze(arguments: Arguments) -> JSONObject:
    _, service = _planning(arguments)
    return _public_plan(service.freeze(_version(arguments), _text(arguments, "confirm_plan")))


def _run_service(workspace: Workspace) -> "RunService":
    from bench.adapters.codex import CodexExecutor
    from bench.runner import RunService

    return RunService(workspace, CodexExecutor())


def _run(arguments: Arguments) -> JSONObject:
    workspace = _workspace(arguments)
    retry = arguments.get("retry_attempt")
    retry_id = uuid4_id(retry) if isinstance(retry, str) else None
    _run_service(workspace).run(_version(arguments), _text(arguments, "confirm_plan"), retry_id)
    return _status_for(workspace)


def _status_for(workspace: Workspace) -> JSONObject:
    from bench.delivery_projection import workspace_projection

    return _json(workspace_projection(workspace))


def _status(arguments: Arguments) -> JSONObject:
    return _status_for(_workspace(arguments))


def _show(arguments: Arguments) -> JSONObject:
    from bench.delivery_projection import artifact_by_id, read_artifact

    workspace = _workspace(arguments)
    state = workspace.read()
    attempt_id = _id(arguments, "attempt_id")
    attempts = [item for item in state.attempts if item.attempt_id == attempt_id]
    if len(attempts) != 1:
        raise BenchError("ATTEMPT_ID_UNKNOWN", attempt_id)
    result = {
        "attempt": attempts[0].model_dump(mode="json"),
        "grades": [
            grade.model_dump(mode="json", exclude={"results"})
            for grade in state.grades
            if grade.attempt_id == attempt_id
        ],
    }
    artifact = arguments.get("artifact")
    if isinstance(artifact, str):
        artifact_id = uuid4_id(artifact)
        item = artifact_by_id(state, artifact_id)
        if item.attempt_id != attempt_id and item.artifact_id != attempts[0].result_artifact_id:
            raise BenchError("ARTIFACT_ATTEMPT_MISMATCH", artifact_id)
        data = read_artifact(state, artifact_id, workspace.read_bytes)
        result["private_artifact"] = _private_artifact(artifact_id, data)
    return _json(result)


def _private_artifact(artifact_id: str, data: bytes) -> JSONObject:
    result: JSONObject = {
        "artifact_id": artifact_id,
        "sha256": bytes_sha256(data),
        "byte_length": len(data),
        "authority": "Explicit private raw data; never executed.",
    }
    try:
        result["content_utf8"] = data.decode("utf-8")
        result["encoding"] = "utf8"
    except UnicodeError:
        result["content_base64"] = base64.b64encode(data).decode("ascii")
        result["encoding"] = "base64"
    return result


def _cancel(arguments: Arguments) -> JSONObject:
    workspace = _workspace(arguments)
    version = workspace.read().version
    _run_service(workspace).cancel(_id(arguments, "attempt_id"), version)
    return _status_for(workspace)


def _recover(arguments: Arguments) -> JSONObject:
    from bench.export import ExportService
    from bench.grading import GradingService
    from bench.human import HumanService
    from bench.retention import RetentionService

    workspace = _workspace(arguments)
    workspace.recovery_read()
    state = workspace.recover_intents(_version(arguments))
    kinds = {item.kind for item in state.pending}
    if "export" in kinds:
        ExportService(workspace).recover(state.version)
    elif "cleanup" in kinds:
        RetentionService(workspace).recover(state.version)
    elif "record" in kinds:
        HumanService(workspace).recover(state.version)
    elif "grade" in kinds:
        GradingService(workspace).recover(state.version)
    elif "freeze" in kinds:
        _planning(arguments)[1].recover(state.version)
    else:
        _run_service(workspace).recover(state.version)
    return _status_for(workspace)


def _grade(arguments: Arguments) -> JSONObject:
    from bench.grading import GradingService

    workspace = _workspace(arguments)
    grade = GradingService(workspace).grade(_id(arguments, "attempt_id"), _version(arguments))
    result = _status_for(workspace)
    result["grade"] = _json(grade.model_dump(mode="json", exclude={"results"}))
    return result


def _record(arguments: Arguments, kind: str) -> JSONObject:
    from bench.human import HumanService
    from bench.human_models import BaselineInput, DecisionInput, HumanReviewInput

    workspace = _workspace(arguments)
    service = HumanService(workspace)
    types: dict[str, type[BaseModel]] = {
        "review": HumanReviewInput,
        "baseline": BaselineInput,
        "decision": DecisionInput,
    }
    entered = load_model(_path(arguments, "file"), types[kind])
    # Validate again with the named model at this narrow external boundary.
    if kind == "review":
        record = service.record_review(
            HumanReviewInput.model_validate(entered.model_dump()), _version(arguments)
        )
    elif kind == "baseline":
        record = service.record_baseline(
            BaselineInput.model_validate(entered.model_dump()), _version(arguments)
        )
    else:
        record = service.record_decision(
            DecisionInput.model_validate(entered.model_dump()), _version(arguments)
        )
    result = _status_for(workspace)
    result["record_id"] = record.record_id
    result["record_kind"] = kind
    return result


def _review(arguments: Arguments) -> JSONObject:
    return _record(arguments, "review")


def _baseline(arguments: Arguments) -> JSONObject:
    return _record(arguments, "baseline")


def _decision(arguments: Arguments) -> JSONObject:
    return _record(arguments, "decision")


def _compare(arguments: Arguments) -> JSONObject:
    return _status_for(_workspace(arguments))


def _history(arguments: Arguments) -> JSONObject:
    from bench.comparison import ComparisonService

    return ComparisonService(_workspace(arguments)).history()


def _export(arguments: Arguments) -> JSONObject:
    from bench.delivery_models import ExportSelection
    from bench.export import ExportService

    workspace = _workspace(arguments)
    selection = load_model(_path(arguments, "selection_file"), ExportSelection)
    record = ExportService(workspace).export(selection, _version(arguments))
    result = _json(record)
    result["relative_bundle_path"] = f"exports/{record.export_id}"
    return result


def _cleanup_plan(arguments: Arguments) -> JSONObject:
    from bench.retention import RetentionService
    from bench.retention_models import CleanupSelection

    selection = load_model(_path(arguments, "selection_file"), CleanupSelection)
    return _json(RetentionService(_workspace(arguments)).plan(selection))


def _cleanup_apply(arguments: Arguments) -> JSONObject:
    from bench.retention import RetentionService
    from bench.retention_models import CleanupPlan
    from bench.workspace import STATE_LIMIT

    plan = load_model(_path(arguments, "plan_file"), CleanupPlan, STATE_LIMIT)
    return _json(
        RetentionService(_workspace(arguments)).apply(
            plan, _version(arguments), _text(arguments, "confirm_plan")
        )
    )


def _cleanup_verify(arguments: Arguments) -> JSONObject:
    from bench.retention import RetentionService

    return _json(RetentionService(_workspace(arguments)).verify(_id(arguments, "receipt_id")))


OPERATIONS: dict[str, Operation] = {
    "cases_list": _cases_list,
    "cases_show": _cases_show,
    "adapter_doctor": _doctor,
    "init": _init,
    "plan": _plan,
    "freeze": _freeze,
    "run": _run,
    "status": _status,
    "show": _show,
    "cancel": _cancel,
    "recover": _recover,
    "grade": _grade,
    "review": _review,
    "baseline": _baseline,
    "decision": _decision,
    "compare": _compare,
    "history": _history,
    "export": _export,
    "cleanup_plan": _cleanup_plan,
    "cleanup_apply": _cleanup_apply,
    "cleanup_verify": _cleanup_verify,
}


def _outcome_exit(command: str, value: JSONObject) -> int:
    cleanup_fields = {"cleanup_apply": ("pending", True), "cleanup_verify": ("verified", False)}
    if command in cleanup_fields:
        field, incomplete_value = cleanup_fields[command]
        return 4 if value.get(field) is incomplete_value else 0
    if command not in {"run", "cancel", "grade", "compare", "recover"}:
        return 0
    return _axes_exit(_domain_axes(value))


def _domain_axes(value: JSONObject) -> JSONObject:
    comparison = value.get("comparison")
    axes = comparison.get("axes") if isinstance(comparison, dict) else value.get("axes")
    return axes if isinstance(axes, dict) else {}


def _axes_exit(axes: JSONObject) -> int:
    if axes.get("execution") == "termination_unknown":
        return 6
    if axes.get("predicates") == "critical_failed":
        return 3
    incomplete = {
        "incomplete",
        "corrupt",
        "deleted",
        "unknown",
        "incompatible",
        "partial",
        "ungraded",
        "limited_unknown",
        "stale",
    }
    return 4 if any(item in incomplete for item in axes.values() if isinstance(item, str)) else 0


def execute(command: str, arguments: Arguments, *, as_json: bool = False) -> None:
    try:
        result = OPERATIONS[command](arguments)
        if command != "cleanup_plan":
            result = {"command_outcome": "fulfilled", **result}
        rendered = (
            json.dumps(result, ensure_ascii=True, allow_nan=False)
            if as_json
            else terminal_json(result)
        )
        typer.echo(rendered)
        exit_code = _outcome_exit(command, result)
    except BenchError as exc:
        typer.echo(terminal_json(safe_error(exc.code, exc.object_id, exc.remedy)), err=True)
        raise typer.Exit(exc.exit_code) from exc
    except (ValidationError, ValueError, KeyError, UnicodeError) as exc:
        typer.echo(
            terminal_json(
                safe_error("INPUT_INVALID", "", "Correct the named input contract and retry.")
            ),
            err=True,
        )
        raise typer.Exit(2) from exc
    except OSError as exc:
        typer.echo(
            terminal_json(
                safe_error(
                    "STORAGE_FAILURE",
                    "",
                    "Preserve owned state and inspect exact pending recovery.",
                )
            ),
            err=True,
        )
        raise typer.Exit(6) from exc
    except Exception as exc:
        # The public CLI boundary must never expose private service locals or raw tracebacks.
        typer.echo(
            terminal_json(
                safe_error(
                    "OPERATION_FAILURE",
                    "",
                    "Preserve owned state and inspect the named operation before recovery.",
                )
            ),
            err=True,
        )
        raise typer.Exit(6) from exc
    if exit_code:
        raise typer.Exit(exit_code)
