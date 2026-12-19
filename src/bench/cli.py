"""Cold command metadata; service imports occur only inside explicit operations."""

from collections.abc import Callable
from pathlib import Path
from typing import Annotated

import typer
from typer.completion import get_completion_inspect_parameters


def _parse_version(value: str) -> int:
    """Reject malformed CAS input without echoing the caller's private value."""
    if value.isascii() and value.isdecimal() and len(value) <= 16:
        return int(value)
    raise typer.BadParameter("Expected a nonnegative state version.")


def _no_paths(_incomplete: str) -> list[str]:
    return []


WorkspaceOption = Annotated[
    Path,
    typer.Option("--workspace", help="Explicit private owned workspace.", autocompletion=_no_paths),
]
VersionOption = Annotated[
    int,
    typer.Option(
        "--expect-version", parser=_parse_version, help="Expected current state version (CAS)."
    ),
]
ConfirmOption = Annotated[
    str, typer.Option("--confirm-plan", help="Full exact reviewed plan SHA-256.")
]
FileArgument = Annotated[
    Path, typer.Argument(help="Bounded explicit JSON input file.", autocompletion=_no_paths)
]
JSONOption = Annotated[bool, typer.Option("--json", help="Strict structural machine output.")]


def _invoke(command: str, *, as_json: bool = False, **arguments: object) -> None:
    from bench.cli_operations import execute

    execute(command, arguments, as_json=as_json)


def cases_list(as_json: JSONOption = False) -> None:
    """List the ten original synthetic cases and their bounded semantics."""
    _invoke("cases_list", as_json=as_json)


def cases_show(case_id: str, as_json: JSONOption = False) -> None:
    """Show the selected packaged case; protected expectations remain separate."""
    _invoke("cases_show", as_json=as_json, case_id=case_id)


def adapter_doctor(profile_id: str, as_json: JSONOption = False) -> None:
    """Read prerequisites without client/model/auth/container/provisioning effects."""
    _invoke("adapter_doctor", as_json=as_json, profile_id=profile_id)


def init_command(
    config_file: FileArgument, workspace: WorkspaceOption, as_json: JSONOption = False
) -> None:
    """Create a new private workspace from approved explicit inputs."""
    _invoke("init", as_json=as_json, config_file=config_file, workspace=workspace)


def plan_command(workspace: WorkspaceOption, as_json: JSONOption = False) -> None:
    """Preview exact schedule, disclosure, enforceable limits and unavailable costs."""
    _invoke("plan", as_json=as_json, workspace=workspace)


def freeze_command(
    workspace: WorkspaceOption,
    expect_version: VersionOption,
    confirm_plan: ConfirmOption,
    as_json: JSONOption = False,
) -> None:
    """Freeze the unchanged reviewed plan under CAS; no inference."""
    _invoke(
        "freeze",
        as_json=as_json,
        workspace=workspace,
        expect_version=expect_version,
        confirm_plan=confirm_plan,
    )


def run_command(
    workspace: WorkspaceOption,
    expect_version: VersionOption,
    confirm_plan: ConfirmOption,
    retry_attempt: Annotated[str | None, typer.Option("--retry-attempt")] = None,
    as_json: JSONOption = False,
) -> None:
    """Run remaining first attempts or one explicit fresh retry; preserve all attempts."""
    _invoke(
        "run",
        as_json=as_json,
        workspace=workspace,
        expect_version=expect_version,
        confirm_plan=confirm_plan,
        retry_attempt=retry_attempt,
    )


def status_command(workspace: WorkspaceOption, as_json: JSONOption = False) -> None:
    """Show independent execution, capture, grading, human and cleanup facts."""
    _invoke("status", as_json=as_json, workspace=workspace)


def show_command(
    attempt_id: str,
    workspace: WorkspaceOption,
    artifact: Annotated[
        str | None,
        typer.Option("--artifact", help="Explicit private artifact read; data is inert."),
    ] = None,
    as_json: JSONOption = False,
) -> None:
    """Inspect an attempt; private raw bytes require an exact artifact ID."""
    _invoke("show", as_json=as_json, workspace=workspace, attempt_id=attempt_id, artifact=artifact)


def cancel_command(
    attempt_id: str, workspace: WorkspaceOption, as_json: JSONOption = False
) -> None:
    """Request owned termination; provider work and charges may remain unknown."""
    _invoke("cancel", as_json=as_json, workspace=workspace, attempt_id=attempt_id)


def recover_command(
    workspace: WorkspaceOption, expect_version: VersionOption, as_json: JSONOption = False
) -> None:
    """Recover exact pending writes/resources; never restart a model conversation."""
    _invoke("recover", as_json=as_json, workspace=workspace, expect_version=expect_version)


def grade_command(
    attempt_id: str,
    workspace: WorkspaceOption,
    expect_version: VersionOption,
    as_json: JSONOption = False,
) -> None:
    """Record deterministic predicates with critical and unknown facts separate."""
    _invoke(
        "grade",
        as_json=as_json,
        workspace=workspace,
        expect_version=expect_version,
        attempt_id=attempt_id,
    )


def review_command(
    file: FileArgument,
    workspace: WorkspaceOption,
    expect_version: VersionOption,
    as_json: JSONOption = False,
) -> None:
    """Import actual locally entered review; never generate scores."""
    _invoke(
        "review", as_json=as_json, workspace=workspace, expect_version=expect_version, file=file
    )


def baseline_command(
    file: FileArgument,
    workspace: WorkspaceOption,
    expect_version: VersionOption,
    as_json: JSONOption = False,
) -> None:
    """Record explicit inspected baseline acceptance or rejection."""
    _invoke(
        "baseline", as_json=as_json, workspace=workspace, expect_version=expect_version, file=file
    )


def decision_command(
    file: FileArgument,
    workspace: WorkspaceOption,
    expect_version: VersionOption,
    as_json: JSONOption = False,
) -> None:
    """Record explicit adoption/rejection/defer; known regressions remain visible."""
    _invoke(
        "decision", as_json=as_json, workspace=workspace, expect_version=expect_version, file=file
    )


def compare_command(workspace: WorkspaceOption, as_json: JSONOption = False) -> None:
    """Read all-attempt distributions and orthogonal status; no quality total."""
    _invoke("compare", as_json=as_json, workspace=workspace)


def history_command(workspace: WorkspaceOption, as_json: JSONOption = False) -> None:
    """Read frozen historical records with original identities and limits."""
    _invoke("history", as_json=as_json, workspace=workspace)


def export_command(
    selection_file: FileArgument,
    workspace: WorkspaceOption,
    expect_version: VersionOption,
    as_json: JSONOption = False,
) -> None:
    """Publish a selected local Markdown/JSON bundle; no Bench upload."""
    _invoke(
        "export",
        as_json=as_json,
        workspace=workspace,
        expect_version=expect_version,
        selection_file=selection_file,
    )


def cleanup_plan(
    selection_file: FileArgument, workspace: WorkspaceOption, as_json: JSONOption = False
) -> None:
    """Read exact removal/preservation plan; save JSON outside the workspace."""
    _invoke("cleanup_plan", as_json=as_json, workspace=workspace, selection_file=selection_file)


def cleanup_apply(
    plan_file: FileArgument,
    workspace: WorkspaceOption,
    expect_version: VersionOption,
    confirm_plan: ConfirmOption,
    as_json: JSONOption = False,
) -> None:
    """Remove exact confirmed owned inventory; preserve original sources."""
    _invoke(
        "cleanup_apply",
        as_json=as_json,
        workspace=workspace,
        expect_version=expect_version,
        plan_file=plan_file,
        confirm_plan=confirm_plan,
    )


def cleanup_verify(
    receipt_id: str, workspace: WorkspaceOption, as_json: JSONOption = False
) -> None:
    """Repeat bounded absence/retained verification without mutations."""
    _invoke("cleanup_verify", as_json=as_json, workspace=workspace, receipt_id=receipt_id)


def _group(help_text: str, commands: dict[str, Callable[..., None]]) -> typer.Typer:
    group = typer.Typer(
        help=help_text, rich_markup_mode=None, pretty_exceptions_enable=False, add_completion=False
    )
    for name, command in commands.items():
        group.command(name)(command)
    return group


def create_app() -> typer.Typer:
    """Zero-argument application factory: metadata only, with no workspace discovery."""
    # Register only static shell classes; install/show callbacks are never exposed.
    get_completion_inspect_parameters()
    app = _group(
        "172X Bench: local evidence-led agent comparisons. Actual execution requires "
        "reviewed profile admission. Operation success does not imply quality or human acceptance.",
        {
            "init": init_command,
            "plan": plan_command,
            "freeze": freeze_command,
            "run": run_command,
            "status": status_command,
            "show": show_command,
            "cancel": cancel_command,
            "recover": recover_command,
            "grade": grade_command,
            "compare": compare_command,
            "history": history_command,
            "export": export_command,
        },
    )
    app.info.name = "bench"
    app.info.no_args_is_help = True
    app.add_typer(
        _group("Original synthetic corpus.", {"list": cases_list, "show": cases_show}), name="cases"
    )
    app.add_typer(
        _group("Cold supported-profile prerequisites.", {"doctor": adapter_doctor}), name="adapter"
    )
    app.add_typer(
        _group(
            "Explicit human-entered facts.",
            {"review": review_command, "baseline": baseline_command, "decision": decision_command},
        ),
        name="record",
    )
    app.add_typer(
        _group(
            "Confirmed finite owned cleanup.",
            {"plan": cleanup_plan, "apply": cleanup_apply, "verify": cleanup_verify},
        ),
        name="cleanup",
    )
    return app


def main() -> None:
    create_app()()
