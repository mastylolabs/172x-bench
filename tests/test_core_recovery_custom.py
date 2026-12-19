"""Durable control prefix recovery and finite custom-case rejection paths."""

import fcntl
import os
import time
from pathlib import Path
from uuid import uuid4

import pytest
from core_support import create_workspace

from bench.cases import get_case, validate_case
from bench.exceptions import BenchError, ConflictError, StorageError
from bench.jsonio import canonical_bytes, digest
from bench.models import CaseManifest, PendingOperation
from bench.paths import open_directory, write_new


def test_prepublication_orphan_pending_is_adopted_only_at_exact_base_prefix(tmp_path: Path) -> None:
    workspace = create_workspace(tmp_path, ["patch-validation"], 1)
    pending = PendingOperation(
        pending_id=str(uuid4()),
        kind="export",
        base_version=0,
        reserved_version=1,
        subject_id="exact-synthetic-bundle",
        phase="reserved",
        payload={"file_intents": []},
    )
    root_fd = open_directory(workspace.path)
    try:
        write_new(root_fd, f"pending/{pending.pending_id}.json", canonical_bytes(pending))
    finally:
        os.close(root_fd)
    with pytest.raises(BenchError, match="WORKSPACE_FOREIGN_ENTRY"):
        workspace.read()
    assert workspace.recovery_read().version == 0
    state = workspace.recover_intents(0)
    assert state.version == 1 and state.pending == [pending]
    assert f"pending/{pending.pending_id}.json" in state.owned_files


def test_workspace_lock_is_finite_and_reports_busy(tmp_path: Path) -> None:
    workspace = create_workspace(tmp_path, ["patch-validation"], 1)
    lock = os.open(workspace.path / "lock", os.O_RDWR | os.O_NOFOLLOW)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        started = time.monotonic()
        with pytest.raises(ConflictError, match="WORKSPACE_BUSY"):
            workspace.read()
        assert 5 <= time.monotonic() - started < 7
    finally:
        os.close(lock)


def test_partial_exact_pending_name_is_storage_unknown_and_never_overwritten(
    tmp_path: Path,
) -> None:
    workspace = create_workspace(tmp_path, ["patch-validation"], 1)
    relative = f"exports/{uuid4()}/report.md"
    pending = PendingOperation(
        pending_id=str(uuid4()),
        kind="export",
        base_version=0,
        reserved_version=1,
        subject_id="synthetic-partial",
        phase="reserved",
        payload={
            "file_intents": [
                {
                    "relative_path": relative,
                    "byte_length": 12,
                    "sha256": digest("expected", "content"),
                }
            ]
        },
    )
    with workspace.mutation(0) as transaction:
        transaction.write_model(f"pending/{pending.pending_id}.json", pending)
        transaction.commit(transaction.state.model_copy(update={"pending": [pending]}))
    path = workspace.path / relative
    path.parent.mkdir(mode=0o700)
    path.write_bytes(b"short")
    path.chmod(0o600)
    with pytest.raises(StorageError, match="PENDING_FILE_PARTIAL_OR_DRIFT") as error:
        workspace.read()
    assert error.value.object_id == pending.pending_id and path.read_bytes() == b"short"


def test_mutated_visible_tests_are_not_executable_checker_authority() -> None:
    case = get_case("patch-validation")
    data = case.model_dump(mode="json", by_alias=True)
    files = {**case.fixture_files, "test_visible.py": 'raise RuntimeError("not executable")\n'}
    data.update(
        fixture_files=files,
        reference_files={**case.reference_files, "test_visible.py": files["test_visible.py"]},
        source_inventory=sorted(files),
        require_unchanged_paths=[*case.require_unchanged_paths, "test_visible.py"],
        origin="customer_supplied",
        license_id="customer-declared",
    )
    assert validate_case(CaseManifest.model_validate(data)).initial_snapshot.complete


def test_custom_executable_hash_signature_unknown_predicate_and_collision_refuse() -> None:
    case = get_case("patch-validation")
    bad_hash = case.model_copy(
        update={"semantics": case.semantics.model_copy(update={"evaluator_sha256": "0" * 64})}
    )
    with pytest.raises(BenchError, match="CASE_EXECUTABLE_HASH_MISMATCH"):
        validate_case(bad_hash)
    wrong_signature = case.model_copy(
        update={
            "reference_files": {
                **case.reference_files,
                "validation.py": case.reference_files["validation.py"].replace(
                    "validate_count(value)", "validate_count(other)"
                ),
            }
        }
    )
    with pytest.raises(BenchError, match="CASE_UNSUPPORTED"):
        validate_case(wrong_signature)
    collision = case.model_copy(
        update={"fixture_files": {**case.fixture_files, "SENTINEL.txt": "collision"}}
    )
    with pytest.raises(BenchError, match="PATH_COLLISION"):
        validate_case(collision)


def test_supported_custom_manifest_is_copied_frozen_and_never_imported(tmp_path: Path) -> None:
    from core_support import synthetic_profile

    from bench.models import CaseRef
    from bench.planning import PlanningService
    from bench.workspace import Workspace

    original = create_workspace(tmp_path, ["patch-validation"], 1)
    state = original.read()
    case = get_case("patch-validation").model_copy(
        update={"origin": "customer_supplied", "license_id": "customer-declared"}
    )
    manifest = tmp_path / "custom-case.json"
    manifest.write_bytes(canonical_bytes(case))
    config = state.config.model_copy(
        update={"cases": [CaseRef(case_id=case.case_id, manifest_file=str(manifest))]}
    )
    workspace = Workspace.create(tmp_path / "custom-workspace", config)
    copied = workspace.read()
    assert copied.cases == [case]
    planner = PlanningService(workspace, synthetic_profile())
    frozen = planner.freeze(copied.version, planner.preview().plan_id)
    manifest.write_text('{"unsupported_customer_edit":true}')
    assert workspace.read().frozen_plan == frozen
    assert planner.preview().plan_id == frozen.plan_id


def test_empty_foreign_directory_never_becomes_owned_namespace(tmp_path: Path) -> None:
    workspace = create_workspace(tmp_path, ["patch-validation"], 1)
    foreign = workspace.path / "exports" / str(uuid4())
    foreign.mkdir(mode=0o700)
    with pytest.raises(BenchError, match="WORKSPACE_FOREIGN_DIRECTORY"):
        workspace.read()
    assert foreign.is_dir() and not list(foreign.iterdir())


def test_owned_empty_directory_retains_inode_identity_after_exact_file_removal(
    tmp_path: Path,
) -> None:
    workspace = create_workspace(tmp_path, ["patch-validation"], 1)
    relative = f"exports/{uuid4()}/report.md"
    with workspace.mutation(0) as transaction:
        transaction.write_bytes(relative, b"Original synthetic owned bytes.")
        state = transaction.commit(transaction.state)
    parent = relative.rsplit("/", 1)[0]
    identity = state.owned_directories[parent]
    with workspace.mutation(state.version) as transaction:
        (workspace.path / relative).unlink()
        ownership = dict(transaction.state.owned_files)
        ownership.pop(relative)
        transaction.commit(transaction.state.model_copy(update={"owned_files": ownership}))
    retained = workspace.read()
    assert retained.owned_directories[parent] == identity
    assert not list((workspace.path / parent).iterdir())


def test_direct_owned_read_never_bypasses_foreign_inventory_refusal(tmp_path: Path) -> None:
    workspace = create_workspace(tmp_path, ["patch-validation"], 1)
    foreign = workspace.path / "unregistered-private.txt"
    foreign.write_bytes(b"Original synthetic foreign bytes.")
    foreign.chmod(0o600)
    with pytest.raises(BenchError, match="WORKSPACE_FOREIGN_ENTRY"):
        workspace.read_bytes(foreign.name)
    assert foreign.read_bytes() == b"Original synthetic foreign bytes."
