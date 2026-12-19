"""Local output evidence: disclosure, inert parity, ownership and forward recovery."""

from pathlib import Path
from typing import cast
from uuid import UUID

import pytest
from typer.testing import CliRunner

import bench.cli_operations as cli_operations
import bench.export as export_module
from bench.cli import create_app
from bench.delivery_models import ExportRecord, ExportSelection, SelectedDerivative, SelectedExcerpt
from bench.delivery_projection import workspace_projection
from bench.exceptions import BenchError, ConflictError, StorageError
from bench.export import ExportService
from bench.jsonio import bytes_sha256, canonical_bytes, parse_json
from bench.models import EvaluationConfig, FileIdentity, WorkspaceState
from bench.paths import write_new
from bench.types import JSONObject
from bench.workspace import Workspace, WorkspaceTransaction

CANARY = "PRIVATE-CALLER-TOKEN-account@example.invalid"
HOSTILE = "\x1b[2J\u202e<img src=https://remote.invalid/x>\n```sh\n$(touch leaked)\n![x](https://remote.invalid)"


def create_workspace(tmp_path: Path) -> Workspace:
    baseline = tmp_path / "caller-private-baseline.txt"
    candidate = tmp_path / "caller-private-candidate.txt"
    baseline.write_text(CANARY, encoding="utf-8")
    candidate.write_text(CANARY + " candidate é", encoding="utf-8")
    config = EvaluationConfig.model_validate(
        {
            "objective_label": CANARY,
            "objective_text": HOSTILE,
            "baseline": {"text_file": str(baseline)},
            "candidate": {"text_file": str(candidate)},
            "cases": [{"case_id": "patch-parse"}],
            "repetitions": 1,
            "provider_disclosure_acknowledged": True,
            "customer_account_usage_acknowledged": True,
        }
    )
    return Workspace.create(tmp_path / "private-workspace", config)


def export_selection(workspace: Workspace, **selected: object) -> ExportSelection:
    data = {"projection_sha256": workspace_projection(workspace).projection_sha256, **selected}
    return ExportSelection.model_validate(data)


def test_default_export_withholds_private_bytes_and_preserves_common_projection(
    tmp_path: Path,
) -> None:
    workspace = create_workspace(tmp_path)
    initial = workspace.read()
    original = (tmp_path / "caller-private-baseline.txt").read_bytes()
    record = ExportService(workspace).export(export_selection(workspace), initial.version)
    root = workspace.path / "exports" / record.export_id
    machine = (root / "comparison.json").read_bytes()
    markdown = (root / "report.md").read_bytes()
    _assert_private_withheld(machine, markdown, tmp_path)
    projection = cast(JSONObject, parse_json(machine, 16 * 1024 * 1024))
    assert projection["workspace_id"] == initial.workspace_id
    assert projection["state_version"] == initial.version
    assert record.acceptance == "not_implied"
    assert record.projection_sha256.encode() in markdown
    assert record.projection_sha256 == projection["projection_sha256"]
    _assert_files_match(record, root)
    assert (tmp_path / "caller-private-baseline.txt").read_bytes() == original
    assert workspace.read().pending == []
    assert (root / "complete").is_file()


def test_explicit_objective_is_inert_and_full_hashes_survive(tmp_path: Path) -> None:
    workspace = create_workspace(tmp_path)
    record = ExportService(workspace).export(export_selection(workspace, sections=["objective"]), 0)
    root = workspace.path / "exports" / record.export_id
    projection = cast(JSONObject, parse_json((root / "comparison.json").read_bytes()))
    selected = cast(JSONObject, projection["selected_data"])
    objective = cast(JSONObject, selected["objective"])
    assert objective["text"] == HOSTILE
    markdown = (root / "report.md").read_text()
    assert "<img" not in markdown
    assert "```" not in markdown
    assert "https://" not in markdown
    assert "![" not in markdown
    assert "\x1b" not in markdown and "\u202e" not in markdown
    assert "&#60;img" in markdown
    assert "&#92;u001b" in markdown
    assert record.projection_sha256 in markdown


def _assert_private_withheld(machine: bytes, markdown: bytes, tmp_path: Path) -> None:
    for forbidden in (CANARY.encode(), str(tmp_path).encode(), HOSTILE.encode()):
        assert forbidden not in machine
        assert forbidden not in markdown


def _assert_files_match(record: "ExportRecord", root: Path) -> None:
    for item in record.files:
        data = (root / item.name).read_bytes()
        assert bytes_sha256(data) == item.sha256
        assert len(data) == item.byte_length


def test_stale_selection_refuses_before_pending_or_namespace_creation(tmp_path: Path) -> None:
    workspace = create_workspace(tmp_path)
    selection = export_selection(workspace)
    with workspace.mutation(0) as transaction:
        transaction.commit(transaction.state)
    with pytest.raises(ConflictError, match="EXPORT_PROJECTION_STALE"):
        ExportService(workspace).export(selection, 1)
    assert not list((workspace.path / "exports").iterdir())
    assert workspace.read().pending == []


def test_export_reserves_all_file_metadata_before_writing_intent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = create_workspace(tmp_path)
    selection = export_selection(workspace)
    initial = (workspace.path / "state.json").read_bytes()
    owned = workspace.read().owned_files
    capacity = WorkspaceTransaction.ensure_capacity

    def refuse_expanded_inventory(
        transaction: WorkspaceTransaction, state: WorkspaceState, additional_bytes: int = 0
    ) -> None:
        if additional_bytes > 512:
            raise BenchError("STATE_CAPACITY_REFUSED")
        capacity(transaction, state, additional_bytes)

    monkeypatch.setattr(WorkspaceTransaction, "ensure_capacity", refuse_expanded_inventory)
    with pytest.raises(BenchError, match="STATE_CAPACITY_REFUSED"):
        ExportService(workspace).export(selection, 0)
    assert (workspace.path / "state.json").read_bytes() == initial
    assert workspace.read().owned_files == owned
    assert not list((workspace.path / "pending").iterdir())
    assert not list((workspace.path / "exports").iterdir())


def test_selected_raw_is_verbatim_and_derivative_has_distinct_identity(tmp_path: Path) -> None:
    workspace = create_workspace(tmp_path)
    state = workspace.read()
    artifact = next(item for item in state.artifacts if item.kind == "input:baseline")
    selected = export_selection(
        workspace,
        raw_artifact_ids=[artifact.artifact_id],
        derivatives=[
            {
                "artifact_id": artifact.artifact_id,
                "sha256": artifact.sha256,
                "redactions": [{"start_byte": 0, "end_byte": 7, "replacement": "[REMOVED]"}],
            }
        ],
    )
    record = ExportService(workspace).export(selected, state.version)
    root = workspace.path / "exports" / record.export_id
    raw = (root / "raw" / artifact.artifact_id).read_bytes()
    assert raw == CANARY.encode() and bytes_sha256(raw) == artifact.sha256
    projection = cast(JSONObject, parse_json((root / "comparison.json").read_bytes()))
    selected_data = cast(JSONObject, projection["selected_data"])
    derivative = cast(JSONObject, cast(list[object], selected_data["derivatives"])[0])
    assert derivative["artifact_id"] != artifact.artifact_id
    assert derivative["derivative_of"] == artifact.artifact_id
    assert derivative["origin"] == "redacted_derivative"
    derived = (root / "derived" / str(derivative["artifact_id"])).read_bytes()
    assert derived == b"[REMOVED]" + CANARY.encode()[7:]
    assert derivative["sha256"] == bytes_sha256(derived)
    assert workspace.read_bytes(artifact.relative_path, artifact.byte_length) == raw


def test_excerpt_requires_exact_hash_and_utf8_byte_boundaries(tmp_path: Path) -> None:
    workspace = create_workspace(tmp_path)
    artifact = next(item for item in workspace.read().artifacts if item.kind == "input:baseline")
    selection = export_selection(
        workspace,
        excerpts=[
            {
                "artifact_id": artifact.artifact_id,
                "sha256": artifact.sha256,
                "start_byte": 0,
                "end_byte": 7,
            }
        ],
    )
    projection = workspace_projection(workspace, selection)
    excerpts = cast(list[object], projection.selected_data["excerpts"])
    assert cast(JSONObject, excerpts[0])["text"] == "PRIVATE"
    incorrect = selection.model_copy(
        update={
            "excerpts": [
                SelectedExcerpt(
                    artifact_id=artifact.artifact_id, sha256="0" * 64, start_byte=0, end_byte=7
                )
            ]
        }
    )
    with pytest.raises(BenchError, match="SELECTION_ARTIFACT_HASH_MISMATCH"):
        workspace_projection(workspace, incorrect)
    candidate = next(item for item in workspace.read().artifacts if item.kind == "input:candidate")
    split_character = export_selection(
        workspace,
        excerpts=[
            {
                "artifact_id": candidate.artifact_id,
                "sha256": candidate.sha256,
                "start_byte": 0,
                "end_byte": candidate.byte_length - 1,
            }
        ],
    )
    with pytest.raises(BenchError, match="EXCERPT_UTF8_BOUNDARY_INVALID"):
        workspace_projection(workspace, split_character)


def test_interrupted_prefix_recovers_only_exact_owned_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = create_workspace(tmp_path)
    writer = WorkspaceTransaction.write_bytes
    failed = False

    def fail_second_file(
        transaction: WorkspaceTransaction, relative: str, data: bytes
    ) -> "FileIdentity":
        nonlocal failed
        if relative.endswith("report.md") and not failed:
            failed = True
            raise StorageError("SIMULATED_STORAGE_FAILURE")
        return writer(transaction, relative, data)

    monkeypatch.setattr(WorkspaceTransaction, "write_bytes", fail_second_file)
    with pytest.raises(StorageError):
        ExportService(workspace).export(export_selection(workspace), 0)
    state = workspace.read()
    assert len(state.pending) == 1
    bundle_id = state.pending[0].subject_id
    before = (workspace.path / "exports" / bundle_id / "comparison.json").read_bytes()
    monkeypatch.setattr(WorkspaceTransaction, "write_bytes", writer)
    recovered = ExportService(workspace).recover(state.version)
    assert recovered.pending == []
    assert (workspace.path / "exports" / bundle_id / "comparison.json").read_bytes() == before
    assert (workspace.path / "exports" / bundle_id / "complete").is_file()
    assert recovered.exports[0]["frozen_state_version"] == 0


def test_foreign_empty_bundle_namespace_is_never_adopted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = create_workspace(tmp_path)
    identity = UUID("12345678-1234-4234-8234-123456789012")
    state_bytes = (workspace.path / "state.json").read_bytes()
    foreign = workspace.path / "exports" / str(identity)
    foreign.mkdir(mode=0o700)
    observed = foreign.lstat()
    monkeypatch.setattr(export_module, "uuid4", lambda: identity)
    with pytest.raises(BenchError, match="WORKSPACE_FOREIGN_DIRECTORY"):
        ExportService(workspace).export(export_selection(workspace), 0)
    assert (workspace.path / "state.json").read_bytes() == state_bytes
    assert (foreign.lstat().st_dev, foreign.lstat().st_ino) == (observed.st_dev, observed.st_ino)
    assert list(foreign.iterdir()) == []


def test_orphan_reserved_intent_recovers_exact_export_without_provider_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = create_workspace(tmp_path)
    commit = WorkspaceTransaction.commit

    def fail_reservation(_transaction: WorkspaceTransaction, _state: object) -> object:
        raise StorageError("SIMULATED_PUBLICATION_FAILURE")

    def refuse_runtime(_workspace: Workspace) -> None:
        pytest.fail("Export recovery constructed an actual executor")

    monkeypatch.setattr(WorkspaceTransaction, "commit", fail_reservation)
    with pytest.raises(StorageError, match="SIMULATED_PUBLICATION_FAILURE"):
        ExportService(workspace).export(export_selection(workspace), 0)
    with pytest.raises(BenchError, match="WORKSPACE_FOREIGN_ENTRY"):
        workspace.read()
    assert workspace.recovery_read().version == 0
    journal = next((workspace.path / "pending").iterdir())
    original = journal.read_bytes()
    monkeypatch.setattr(WorkspaceTransaction, "commit", commit)
    monkeypatch.setattr(cli_operations, "_run_service", refuse_runtime)
    result = CliRunner().invoke(
        create_app(),
        ["recover", "--workspace", str(workspace.path), "--expect-version", "0", "--json"],
    )
    assert result.exit_code in {0, 4}, result.output
    assert '"command_outcome": "fulfilled"' in result.output
    recovered = workspace.read()
    assert recovered.pending == []
    assert recovered.exports[0]["frozen_state_version"] == 0
    assert journal.read_bytes() == original
    root = workspace.path / "exports" / str(recovered.exports[0]["export_id"])
    assert (root / "complete").is_file()


def test_partial_named_file_refuses_recovery_without_overwrite_or_purge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = create_workspace(tmp_path)
    writer = WorkspaceTransaction.write_bytes
    partial = b"preserve partial bytes"

    def write_partial(
        transaction: WorkspaceTransaction, relative: str, data: bytes
    ) -> FileIdentity:
        if relative.endswith("report.md"):
            write_new(transaction.root_fd, relative, partial)
            raise StorageError("SIMULATED_PARTIAL_WRITE")
        return writer(transaction, relative, data)

    monkeypatch.setattr(WorkspaceTransaction, "write_bytes", write_partial)
    with pytest.raises(StorageError, match="SIMULATED_PARTIAL_WRITE"):
        ExportService(workspace).export(export_selection(workspace), 0)
    root = next((workspace.path / "exports").iterdir())
    prefix = (root / "comparison.json").read_bytes()
    monkeypatch.setattr(WorkspaceTransaction, "write_bytes", writer)
    with pytest.raises(StorageError, match="PENDING_FILE_PARTIAL_OR_DRIFT"):
        ExportService(workspace).recover(1)
    assert (root / "report.md").read_bytes() == partial
    assert (root / "comparison.json").read_bytes() == prefix
    assert not (root / "complete").exists()
    assert len(list((workspace.path / "pending").iterdir())) == 1


def test_init_never_echoes_private_paths_or_input_contents(tmp_path: Path) -> None:
    source_workspace = create_workspace(tmp_path)
    config_file = tmp_path / "private-config.json"
    config_file.write_bytes(canonical_bytes(source_workspace.read().config))
    target = tmp_path / "second-private-workspace"
    result = CliRunner().invoke(
        create_app(), ["init", str(config_file), "--workspace", str(target), "--json"]
    )
    assert result.exit_code == 0, result.output
    assert CANARY not in result.output
    assert str(tmp_path) not in result.output
    assert HOSTILE not in result.output
    assert '"workspace_id"' in result.output
    assert Workspace(target).read().version == 0


def test_complete_marker_before_result_index_remains_pending_until_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = create_workspace(tmp_path)
    commit = WorkspaceTransaction.commit

    def fail_final_index(
        transaction: WorkspaceTransaction, state: WorkspaceState
    ) -> WorkspaceState:
        if state.exports and not transaction.state.exports:
            raise StorageError("SIMULATED_EXPORT_INDEX_FAILURE")
        return commit(transaction, state)

    monkeypatch.setattr(WorkspaceTransaction, "commit", fail_final_index)
    with pytest.raises(StorageError, match="SIMULATED_EXPORT_INDEX_FAILURE"):
        ExportService(workspace).export(export_selection(workspace), 0)
    state = workspace.read()
    assert len(state.pending) == 1 and state.exports == []
    root = workspace.path / "exports" / state.pending[0].subject_id
    before = {path.name: path.read_bytes() for path in root.iterdir()}
    assert "complete" in before
    monkeypatch.setattr(WorkspaceTransaction, "commit", commit)
    recovered = ExportService(workspace).recover(state.version)
    assert recovered.pending == [] and len(recovered.exports) == 1
    assert {path.name: path.read_bytes() for path in root.iterdir()} == before


@pytest.mark.parametrize(
    "data",
    [
        b'{"projection_sha256":"a","projection_sha256":"b"}',
        b'{"schema_version":NaN}',
        b'{"schema_version":Infinity}',
    ],
)
def test_selection_json_rejects_duplicates_and_nonfinite_values(data: bytes) -> None:
    with pytest.raises(BenchError):
        parse_json(data)


def test_unsupported_selection_and_reversed_redaction_refuse(tmp_path: Path) -> None:
    workspace = create_workspace(tmp_path)
    with pytest.raises(ValueError):
        export_selection(workspace, sections=["source_paths"])
    with pytest.raises(ValueError):
        SelectedDerivative.model_validate(
            {
                "artifact_id": "12345678-1234-4234-8234-123456789012",
                "sha256": "0" * 64,
                "redactions": [{"start_byte": 4, "end_byte": 2, "replacement": ""}],
            }
        )


def test_historical_export_does_not_change_when_current_state_changes(tmp_path: Path) -> None:
    workspace = create_workspace(tmp_path)
    record = ExportService(workspace).export(export_selection(workspace), 0)
    root = workspace.path / "exports" / record.export_id
    before = {item.name: (root / item.name).read_bytes() for item in record.files}
    state = workspace.read()
    with workspace.mutation(state.version) as transaction:
        transaction.commit(transaction.state.model_copy(update={"cleanup_state": "pending"}))
    assert {item.name: (root / item.name).read_bytes() for item in record.files} == before
    assert record.frozen_state_version == 0
    assert canonical_bytes(record) == canonical_bytes(workspace.read().exports[0])
