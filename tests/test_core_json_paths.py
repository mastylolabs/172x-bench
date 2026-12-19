"""Boundary regressions independent of business-model construction internals."""

import os
import subprocess
import sys
from pathlib import Path

import pytest
from core_support import create_workspace
from pydantic import ValidationError

from bench.exceptions import BenchError, ConflictError
from bench.jsonio import canonical_bytes, digest, parse_json, validate_model
from bench.models import Allowance, EvaluationConfig
from bench.types import relative_path


@pytest.mark.parametrize(
    "data", [b'{"a":1,"a":2}', b'{"a":NaN}', b'{"a":Infinity}', b'"\xff"', b'{"a":']
)
def test_json_refuses_duplicate_nonfinite_and_malformed(data: bytes) -> None:
    with pytest.raises(BenchError):
        parse_json(data)


@pytest.mark.parametrize(
    "path", ["/a", "../a", "a/../b", "a//b", "a/.git/b", "a\x00b", "a\nb", "C:/x", "file:x", "a\\b"]
)
def test_relative_path_refuses_unsafe_names(path: str) -> None:
    with pytest.raises(ValueError):
        relative_path(path)


def test_canonical_unicode_domain_and_self_projection() -> None:
    assert canonical_bytes({"z": "é", "a": 1}) == '{"a":1,"z":"é"}'.encode()
    assert digest("a", {"id": "one", "x": 1}, ("id",)) == digest(
        "a", {"id": "two", "x": 1}, ("id",)
    )
    assert digest("a", {"x": 1}) != digest("b", {"x": 1})


@pytest.mark.parametrize("value", [True, "60", 60.0])
def test_allowance_does_not_coerce(value: object) -> None:
    with pytest.raises(ValidationError):
        Allowance.model_validate({"max_launch_attempts": value})


def test_config_rejects_boolean_schema_unknown_and_coercion(tmp_path: Path) -> None:
    workspace = create_workspace(tmp_path, ["patch-validation"], 1)
    data = workspace.read().config.model_dump(mode="json")
    data["schema_version"] = True
    with pytest.raises(BenchError):
        validate_model(canonical_bytes(data), EvaluationConfig)
    data["schema_version"] = 1
    data["unexpected"] = "value"
    with pytest.raises(BenchError):
        validate_model(canonical_bytes(data), EvaluationConfig)


def test_private_modes_and_immutable_inventory_cas(tmp_path: Path) -> None:
    workspace = create_workspace(tmp_path, ["patch-validation"], 1)
    state = workspace.read()
    assert workspace.path.stat().st_mode & 0o777 == 0o700
    assert all(
        (workspace.path / path).stat().st_mode & 0o777 == 0o600 for path in state.owned_files
    )
    with pytest.raises(ConflictError), workspace.mutation(99):
        pytest.fail("stale mutation entered")
    with workspace.mutation(state.version) as transaction:
        transaction.commit(state)
    assert workspace.read().version == state.version + 1


@pytest.mark.parametrize("kind", ["foreign", "symlink", "hardlink"])
def test_owned_workspace_refuses_foreign_and_linked_entries(tmp_path: Path, kind: str) -> None:
    workspace = create_workspace(tmp_path, ["patch-validation"], 1)
    foreign = workspace.path / "foreign"
    if kind == "symlink":
        foreign.symlink_to(tmp_path / "baseline.txt")
    elif kind == "hardlink":
        os.link(tmp_path / "baseline.txt", foreign)
    else:
        foreign.write_bytes(b"foreign")
        foreign.chmod(0o600)
    with pytest.raises(BenchError):
        workspace.read()


@pytest.mark.parametrize("control", ["owner.json", "state.json", "lock"])
def test_owned_fifo_control_refuses_without_waiting_for_another_process(
    tmp_path: Path, control: str
) -> None:
    workspace = create_workspace(tmp_path, ["patch-validation"], 1)
    caller = tmp_path / "baseline.txt"
    original = caller.read_bytes()
    path = workspace.path / control
    path.unlink()
    os.mkfifo(path, mode=0o600)
    script = """
import sys
from pathlib import Path
from bench.exceptions import BenchError
from bench.workspace import Workspace
try:
    Workspace(Path(sys.argv[1])).read()
except BenchError as error:
    print(error.code)
    sys.exit(0)
sys.exit(1)
"""
    observed = subprocess.run(
        [sys.executable, "-I", "-B", "-c", script, str(workspace.path)],
        capture_output=True,
        check=False,
        timeout=3,
    )
    assert observed.returncode == 0
    assert observed.stdout.strip() == b"FILE_OWNERSHIP_INVALID"
    assert caller.read_bytes() == original
