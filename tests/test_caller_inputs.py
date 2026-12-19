"""Caller special files must refuse before waiting for another process."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from core_support import create_workspace

from bench.jsonio import canonical_bytes
from bench.models import EvaluationConfig, SourceInput


@pytest.mark.parametrize("kind", ["regular", "symlink", "hardlink", "directory", "fifo"])
def test_caller_file_reader_accepts_only_single_link_regular_files(
    tmp_path: Path, kind: str
) -> None:
    original = tmp_path / "original"
    original.write_bytes(b"caller bytes")
    target = tmp_path / "input"
    if kind == "regular":
        target.write_bytes(original.read_bytes())
    elif kind == "symlink":
        target.symlink_to(original)
    elif kind == "hardlink":
        os.link(original, target)
    elif kind == "directory":
        target.mkdir()
    else:
        os.mkfifo(target, mode=0o600)
    script = """
import sys
from pathlib import Path
from bench.exceptions import BenchError
from bench.jsonio import read_regular
try:
    sys.stdout.buffer.write(read_regular(Path(sys.argv[1]), 64))
except BenchError as error:
    print(error.code)
    sys.exit(2)
"""
    observed = subprocess.run(
        [sys.executable, "-I", "-B", "-c", script, str(target)],
        capture_output=True,
        check=False,
        timeout=3,
    )
    assert observed.returncode == (0 if kind == "regular" else 2)
    expected = b"caller bytes" if kind == "regular" else b"INPUT_FILE_UNSUPPORTED\n"
    if kind == "symlink":
        expected = b"INPUT_OPEN_REFUSED\n"
    assert observed.stdout == expected
    assert original.read_bytes() == b"caller bytes"


def _fifo_config(config: EvaluationConfig, fifo: Path, route: str) -> EvaluationConfig:
    reference = SourceInput(path=str(fifo), label="Caller fixture")
    baseline = config.baseline
    if route == "instruction":
        baseline = baseline.model_copy(update={"text_file": str(fifo)})
    elif route == "reference":
        baseline = baseline.model_copy(update={"references": [reference]})
    changes: dict[str, object] = {"baseline": baseline}
    if route == "approved":
        changes["approved_input_inventory"] = [reference]
    return config.model_copy(update=changes)


@pytest.mark.parametrize("route", ["config", "instruction", "reference", "approved"])
def test_public_init_refuses_caller_fifo_without_creating_a_workspace(
    tmp_path: Path, route: str
) -> None:
    seeded = create_workspace(tmp_path, ["patch-validation"], 1)
    original = (tmp_path / "baseline.txt").read_bytes()
    fifo = tmp_path / "caller.fifo"
    os.mkfifo(fifo, mode=0o600)
    config = _fifo_config(seeded.read().config, fifo, route)
    config_path = tmp_path / "config.json"
    config_path.write_bytes(canonical_bytes(config))
    output = tmp_path / "never-created-workspace"
    observed = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-m",
            "bench",
            "init",
            str(fifo if route == "config" else config_path),
            "--workspace",
            str(output),
            "--json",
        ],
        capture_output=True,
        check=False,
        timeout=3,
    )
    assert observed.returncode == 2
    assert observed.stdout == b""
    assert json.loads(observed.stderr)["error"]["code"] == "INPUT_FILE_UNSUPPORTED"
    assert not output.exists()
    assert (tmp_path / "baseline.txt").read_bytes() == original
