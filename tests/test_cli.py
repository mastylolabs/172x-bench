"""Rendered command boundary and cold discovery evidence without external runtime effects."""

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import cast

import pytest
from typer.testing import CliRunner

from bench.adapters.registry import get_profile
from bench.cli import create_app
from bench.cli_operations import OPERATIONS, Arguments
from bench.delivery_models import ExportSelection
from bench.jsonio import canonical_bytes
from bench.types import JSONObject

runner = CliRunner()


@pytest.mark.parametrize(
    "prefix",
    [
        [],
        ["cases"],
        ["cases", "list"],
        ["cases", "show"],
        ["adapter", "doctor"],
        ["init"],
        ["plan"],
        ["freeze"],
        ["run"],
        ["status"],
        ["show"],
        ["cancel"],
        ["recover"],
        ["grade"],
        ["record", "review"],
        ["record", "baseline"],
        ["record", "decision"],
        ["compare"],
        ["history"],
        ["export"],
        ["cleanup", "plan"],
        ["cleanup", "apply"],
        ["cleanup", "verify"],
    ],
)
def test_every_help_is_cold_plain_and_narrow(prefix: list[str], tmp_path: Path) -> None:
    result = runner.invoke(
        create_app(), [*prefix, "--help"], env={"NO_COLOR": "1", "COLUMNS": "40"}
    )
    assert result.exit_code == 0
    assert "Usage:" in result.output
    assert "\x1b" not in result.output
    assert not list(tmp_path.iterdir())


def test_isolated_installed_factory_does_not_load_mutating_services(tmp_path: Path) -> None:
    program = "\n".join(
        [
            "import sys",
            "from bench.cli import create_app",
            "from typer.testing import CliRunner",
            "app = create_app()",
            "result = CliRunner().invoke(app, ['--help'])",
            "assert result.exit_code == 0",
            "assert 'bench.cli_operations' not in sys.modules",
            "assert 'bench.workspace' not in sys.modules",
            "assert 'bench.adapters.codex' not in sys.modules",
            "print('cold factory verified')",
        ]
    )
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", program],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "cold factory verified"
    assert not list(tmp_path.iterdir())


def test_isolated_module_route_matches_standalone_help(tmp_path: Path) -> None:
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-m", "bench", "--help"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "NO_COLOR": "1", "COLUMNS": "40"},
    )
    assert result.returncode == 0
    assert "172X Bench" in result.stdout
    assert "\x1b" not in result.stdout
    assert "--install-completion" not in result.stdout


def test_isolated_completion_never_imports_services_or_lists_private_paths(tmp_path: Path) -> None:
    program = "\n".join(
        [
            "import sys",
            "from bench.cli import create_app",
            "from typer.testing import CliRunner",
            "result = CliRunner().invoke(create_app(), [], prog_name='bench', env={",
            "    '_BENCH_COMPLETE': 'complete_bash',",
            "    'COMP_WORDS': 'bench run --workspace /private/sentinel',",
            "    'COMP_CWORD': '3',",
            "})",
            "assert result.exit_code == 0, result.output",
            "assert result.output.strip() == '', result.output",
            "assert 'bench.cli_operations' not in sys.modules",
            "assert 'bench.workspace' not in sys.modules",
            "assert 'bench.adapters.codex' not in sys.modules",
            "print('cold completion verified')",
        ]
    )
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", program],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "cold completion verified"
    assert not list(tmp_path.iterdir())


def test_corpus_lists_all_ten_original_cases_without_private_inputs() -> None:
    result = runner.invoke(create_app(), ["cases", "list", "--json"])
    output = json.loads(result.output)
    assert result.exit_code == 0
    assert len(output["cases"]) == 10
    assert len({item["primary_dimension"] for item in output["cases"]}) == 5
    assert all(item["origin"] == "original_public" for item in output["cases"])
    assert output["command_outcome"] == "fulfilled"


def test_doctor_does_not_launch_write_or_disclose_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse_effect(*_args: object, **_kwargs: object) -> None:
        pytest.fail("cold doctor attempted an external/write effect")

    monkeypatch.setattr(subprocess, "Popen", refuse_effect)
    monkeypatch.setattr(subprocess, "run", refuse_effect)
    monkeypatch.setattr(os, "symlink", refuse_effect)
    monkeypatch.setattr(Path, "write_bytes", refuse_effect)
    monkeypatch.setattr(Path, "write_text", refuse_effect)
    result = runner.invoke(
        create_app(), ["adapter", "doctor", "codex-dynamic-product-v1", "--json"]
    )
    payload = json.loads(result.output)
    assert result.exit_code == 0
    assert payload["live_checks"] == "not_performed"
    assert payload["authentication"] == "unknown"
    assert payload["profile"]["admitted"] is get_profile().admitted


@pytest.mark.parametrize("private", ["secret@example.invalid", "/private/sentinel/key", "\x1b[2J"])
def test_invalid_config_errors_do_not_echo_private_input(private: str, tmp_path: Path) -> None:
    source = tmp_path / "config.json"
    source.write_text(json.dumps({"objective_label": private, "unexpected": private}))
    result = runner.invoke(
        create_app(), ["init", str(source), "--workspace", str(tmp_path / "workspace")]
    )
    assert result.exit_code == 2
    assert "SCHEMA_INVALID" in result.output
    assert private not in result.output
    assert str(tmp_path) not in result.output
    assert "Traceback" not in result.output
    assert not (tmp_path / "workspace").exists()


@pytest.mark.parametrize(
    "arguments",
    [
        ["run", "--fake"],
        ["run", "--simulation"],
        ["configure"],
        ["resume"],
        ["export", "--force"],
        ["cleanup", "apply", "--force"],
    ],
)
def test_no_unsupported_public_modes_or_force(arguments: list[str]) -> None:
    result = runner.invoke(create_app(), arguments)
    assert result.exit_code == 2


@pytest.mark.parametrize(
    "axes,expected",
    [
        ({"predicates": "critical_failed"}, 3),
        ({"predicates": "unknown"}, 4),
        ({"repetitions": "incomplete"}, 4),
        ({"execution": "termination_unknown"}, 6),
        ({"predicates": "clear"}, 0),
    ],
)
def test_actual_cli_exit_mapping_preserves_domain_axes(
    axes: JSONObject, expected: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    def comparison(_arguments: Arguments) -> JSONObject:
        return {"comparison": {"axes": axes}}

    monkeypatch.setitem(OPERATIONS, "compare", comparison)
    result = runner.invoke(create_app(), ["compare", "--workspace", "/explicit/path", "--json"])
    assert result.exit_code == expected
    assert json.loads(result.output)["comparison"]["axes"] == axes
    assert json.loads(result.output)["command_outcome"] == "fulfilled"


def test_strict_selection_duplicate_and_nonfinite_errors_are_safe(tmp_path: Path) -> None:
    from bench.exceptions import BenchError
    from bench.jsonio import load_model

    source = tmp_path / "selection.json"
    source.write_bytes(b'{"projection_sha256":"private","projection_sha256":NaN}')
    with pytest.raises(BenchError):
        load_model(source, ExportSelection)
    assert source.read_bytes() == b'{"projection_sha256":"private","projection_sha256":NaN}'


def test_plain_json_output_keeps_complete_binding_hash(monkeypatch: pytest.MonkeyPatch) -> None:
    digest = "1234567890abcdef" * 4

    def plan(_arguments: Arguments) -> JSONObject:
        return {"plan_id": digest, "cost_status": "Cost estimate unavailable"}

    monkeypatch.setitem(OPERATIONS, "plan", plan)
    result = runner.invoke(
        create_app(),
        ["plan", "--workspace", "/explicit/path"],
        env={"NO_COLOR": "1", "COLUMNS": "30"},
    )
    assert result.exit_code == 0
    assert digest in result.output
    parsed = cast(JSONObject, json.loads(result.output))
    assert canonical_bytes(parsed) == canonical_bytes(
        {
            "command_outcome": "fulfilled",
            "plan_id": digest,
            "cost_status": "Cost estimate unavailable",
        }
    )


def test_invalid_cas_value_does_not_echo_the_submitted_private_text() -> None:
    private = "SECRET-ACCOUNT-token@example.invalid"
    result = runner.invoke(
        create_app(),
        [
            "freeze",
            "--workspace",
            "/explicit/path",
            "--expect-version",
            private,
            "--confirm-plan",
            "0" * 64,
        ],
    )
    assert result.exit_code == 2
    assert private not in result.output
    assert "Expected a nonnegative state version" in result.output
