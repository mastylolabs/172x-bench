"""Private descriptor-owned state, immutable artifacts, locking and CAS transitions."""

import fcntl
import os
import stat
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Literal, TypeVar
from uuid import uuid4

from pydantic import BaseModel

from bench.exceptions import BenchError, ConflictError, StorageError
from bench.jsonio import canonical_bytes, read_regular, validate_model
from bench.models import (
    Artifact,
    Attempt,
    EvaluationConfig,
    FileIdentity,
    PendingOperation,
    StrictModel,
    WorkspaceState,
)
from bench.paths import (
    directory_inventory,
    inventory,
    open_directory,
    owned_parents,
    private_regular,
    read_owned,
    write_new,
)
from bench.types import RecordID

ModelT = TypeVar("ModelT", bound=BaseModel)
STATE_LIMIT = 8 * 1024 * 1024
STANDARD_DIRECTORIES = ("inputs", "attempts", "grades", "human", "exports", "receipts", "pending")

if TYPE_CHECKING:
    from bench.models import CaseManifest


class Owner(StrictModel):
    schema_version: Literal[1] = 1
    workspace_id: RecordID
    device: int
    inode: int
    uid: int


class WorkspaceTransaction:
    def __init__(self, workspace: "Workspace", root_fd: int, state: WorkspaceState) -> None:
        self.workspace = workspace
        self.root_fd = root_fd
        self.state = state
        self.owned_files = dict(state.owned_files)
        self.owned_directories = dict(state.owned_directories)
        self.committed = False

    def write_bytes(self, relative_path: str, data: bytes) -> FileIdentity:
        identity = write_new(self.root_fd, relative_path, data)
        self._register_parents(relative_path)
        self.owned_files[relative_path] = identity
        return identity

    def write_model(self, relative_path: str, model: BaseModel) -> FileIdentity:
        if isinstance(model, PendingOperation):
            pending = [item for item in self.state.pending if item.pending_id != model.pending_id]
            self.ensure_capacity(self.state.model_copy(update={"pending": [*pending, model]}), 512)
        return self.write_bytes(relative_path, canonical_bytes(model))

    def ensure_capacity(self, state: WorkspaceState, additional_bytes: int = 0) -> None:
        """Refuse a known oversized transition before publishing its immutable intent."""
        projected = state.model_copy(
            update={
                "version": self.state.version + 1,
                "owned_files": self.owned_files,
                "owned_directories": self.owned_directories,
            }
        )
        if additional_bytes < 0 or len(canonical_bytes(projected)) + additional_bytes > STATE_LIMIT:
            raise BenchError(
                "STATE_CAPACITY_REFUSED",
                remedy="Preserve history; select an explicit owned cleanup before retrying.",
            )

    def adopt_pending_file(self, relative_path: str) -> FileIdentity:
        data, identity = read_owned(self.root_fd, relative_path, 67108864)
        if not _pending_file_matches(self.state, relative_path, data):
            raise BenchError("PENDING_FILE_NOT_AUTHORIZED")
        self.owned_files[relative_path] = identity
        self._register_parents(relative_path)
        return identity

    def _register_parents(self, relative: str) -> None:
        for path, identity in owned_parents(self.root_fd, relative).items():
            previous = self.owned_directories.get(path)
            if previous is not None and previous != identity:
                raise BenchError("OWNED_DIRECTORY_DRIFT")
            self.owned_directories[path] = identity

    def commit(self, state: WorkspaceState) -> WorkspaceState:
        if self.committed:
            raise ConflictError("TRANSACTION_ALREADY_COMMITTED")
        if state.workspace_id != self.state.workspace_id:
            raise BenchError("WORKSPACE_ID_MISMATCH")
        data = state.model_dump(mode="json", by_alias=True)
        data.update(version=self.state.version + 1)
        # A caller may remove exact owned targets for retention, but cannot introduce ownership.
        removed = set(self.state.owned_files) - set(state.owned_files)
        files = {key: value for key, value in self.owned_files.items() if key not in removed}
        data["owned_files"] = {key: value.model_dump(mode="json") for key, value in files.items()}
        data["owned_directories"] = {
            key: value.model_dump(mode="json") for key, value in self.owned_directories.items()
        }
        next_state = WorkspaceState.model_validate(data)
        self.workspace._write_state(self.root_fd, next_state)
        self.committed = True
        self.state = next_state
        return next_state


class Workspace:
    def __init__(self, path: Path) -> None:
        self.path = path.absolute()

    @classmethod
    def create(cls, path: Path, config: EvaluationConfig) -> "Workspace":
        from bench.cases import get_case, validate_case
        from bench.jsonio import load_model
        from bench.models import CaseManifest

        cls._location_guard(path.absolute())
        cases = []
        for ref in config.cases:
            manifest = (
                load_model(Path(ref.manifest_file), CaseManifest)
                if ref.manifest_file
                else get_case(ref.case_id)
            )
            if manifest.case_id != ref.case_id:
                raise BenchError("CASE_ID_MISMATCH", ref.case_id)
            if ref.manifest_file and manifest.origin != "customer_supplied":
                raise BenchError("CUSTOM_CASE_PROVENANCE_REQUIRED", ref.case_id)
            cases.append(validate_case(manifest).manifest)
        inputs = cls._collect_inputs(config)
        workspace = cls(path)
        workspace._initialize(config, cases, inputs)
        return workspace

    @staticmethod
    def _location_guard(path: Path) -> None:
        if os.name != "posix":
            raise BenchError("PLATFORM_UNSUPPORTED")
        for ancestor in (path, *path.parents):
            if ancestor.is_symlink():
                raise BenchError("WORKSPACE_ANCESTRY_SYMLINK")
            if (ancestor / ".git").exists() or (ancestor / ".git").is_symlink():
                raise BenchError("WORKSPACE_GIT_ANCESTRY")

    @staticmethod
    def _collect_inputs(config: EvaluationConfig) -> list[tuple[str, bytes]]:
        result = [("config", canonical_bytes(config))]
        for side in ("baseline", "candidate"):
            instructions = config.baseline if side == "baseline" else config.candidate
            data = read_regular(Path(instructions.text_file), 65536)
            _utf8(data)
            result.append((f"input:{side}", data))
            for reference in instructions.references:
                data = read_regular(Path(reference.path), 65536)
                _utf8(data)
                result.append((f"reference:{side}:{reference.label}", data))
        for reference in config.approved_input_inventory:
            result.append(
                (f"approved:{reference.label}", read_regular(Path(reference.path), 1048576))
            )
        return result

    def _initialize(
        self, config: EvaluationConfig, cases: list["CaseManifest"], inputs: list[tuple[str, bytes]]
    ) -> None:
        _create_empty_root(self.path)
        root_fd = open_directory(self.path)
        try:
            info = os.fstat(root_fd)
            workspace_id = str(uuid4())
            owner = Owner(
                workspace_id=workspace_id, device=info.st_dev, inode=info.st_ino, uid=info.st_uid
            )
            write_new(root_fd, "owner.json", canonical_bytes(owner))
            write_new(root_fd, "lock", b"")
            for name in STANDARD_DIRECTORIES:
                os.mkdir(name, 0o700, dir_fd=root_fd)
            files: dict[str, FileIdentity] = {}
            artifacts: list[Artifact] = []
            case_inputs = [(f"case:{case.case_id}", canonical_bytes(case)) for case in cases]
            for kind, data in [*inputs, *case_inputs]:
                artifact_id = str(uuid4())
                relative = f"inputs/{artifact_id}"
                identity = write_new(root_fd, relative, data)
                files[relative] = identity
                artifacts.append(
                    Artifact(
                        artifact_id=artifact_id,
                        relative_path=relative,
                        kind=kind,
                        byte_length=len(data),
                        sha256=identity.sha256,
                        origin="customer_supplied",
                        content_trust="customer_supplied",
                    )
                )
            state = WorkspaceState(
                workspace_id=workspace_id,
                config=config,
                cases=cases,
                owned_files=files,
                owned_directories=directory_inventory(root_fd),
                artifacts=artifacts,
            )
            self._write_state(root_fd, state, new=True)
        except OSError as exc:
            raise StorageError("WORKSPACE_INIT_INCOMPLETE") from exc
        finally:
            os.close(root_fd)

    @contextmanager
    def _locked(self, *, exclusive: bool) -> Iterator[int]:
        root_fd = open_directory(self.path)
        lock_fd = -1
        try:
            self._verify_owner(root_fd)
            lock_fd = os.open("lock", os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root_fd)
            private_regular(os.fstat(lock_fd))
            _acquire_lock(lock_fd, exclusive)
            yield root_fd
        except OSError as exc:
            raise StorageError("WORKSPACE_IO_FAILED") from exc
        finally:
            if lock_fd >= 0:
                os.close(lock_fd)
            os.close(root_fd)

    def _verify_owner(self, root_fd: int) -> None:
        data, _ = read_owned(root_fd, "owner.json", 4096)
        owner = validate_model(data, Owner)
        info = os.fstat(root_fd)
        if (owner.device, owner.inode, owner.uid) != (info.st_dev, info.st_ino, info.st_uid):
            raise BenchError("WORKSPACE_OWNER_MISMATCH")

    def _load_state(self, root_fd: int, *, allow_orphans: bool = False) -> WorkspaceState:
        data, _ = read_owned(root_fd, "state.json", STATE_LIMIT)
        state = validate_model(data, WorkspaceState, STATE_LIMIT)
        owner_data, _ = read_owned(root_fd, "owner.json", 4096)
        if validate_model(owner_data, Owner).workspace_id != state.workspace_id:
            raise BenchError("WORKSPACE_STATE_OWNER_MISMATCH")
        actual = set(inventory(root_fd))
        self._verify_inventory(root_fd, state, actual, allow_orphans)
        _verify_directories(root_fd, state)
        _verify_immutable_files(root_fd, state, actual)
        return state

    def _verify_inventory(
        self, root_fd: int, state: WorkspaceState, actual: set[str], allow_orphans: bool
    ) -> None:
        expected = {"owner.json", "state.json", "lock", *state.owned_files}
        unknown = {
            name
            for name in actual - expected
            if not self._pending_inventory_file(root_fd, name, state)
        }
        if allow_orphans:
            unknown = {name for name in unknown if not self._valid_orphan(root_fd, name, state)}
        if unknown:
            raise BenchError("WORKSPACE_FOREIGN_ENTRY")

    @staticmethod
    def _pending_inventory_file(root_fd: int, relative: str, state: WorkspaceState) -> bool:
        if not any(_pending_intent(operation, relative) for operation in state.pending):
            return False
        data, _ = read_owned(root_fd, relative, 67108864)
        if not _pending_file_matches(state, relative, data):
            operation = next(item for item in state.pending if _pending_intent(item, relative))
            raise StorageError(
                "PENDING_FILE_PARTIAL_OR_DRIFT",
                operation.pending_id,
                "Preserve files; inspect the named pending inventory; do not overwrite or delete.",
            )
        return True

    @staticmethod
    def _valid_orphan(root_fd: int, relative: str, state: WorkspaceState) -> bool:
        if not relative.startswith("pending/") or not relative.endswith(".json"):
            return False
        data, _ = read_owned(root_fd, relative, 1048576)
        pending = validate_model(data, PendingOperation)
        return (
            relative == f"pending/{pending.pending_id}.json"
            and pending.base_version == state.version
            and pending.reserved_version == state.version + 1
        )

    def read(self) -> WorkspaceState:
        with self._locked(exclusive=False) as root_fd:
            return self._load_state(root_fd)

    def recovery_read(self) -> WorkspaceState:
        with self._locked(exclusive=False) as root_fd:
            return self._load_state(root_fd, allow_orphans=True)

    def recover_intents(self, expect_version: int) -> WorkspaceState:
        with self.mutation(expect_version, allow_orphans=True) as transaction:
            state = transaction.state
            orphans = [
                name
                for name in inventory(transaction.root_fd)
                if name.startswith("pending/") and name not in state.owned_files
            ]
            if not orphans:
                return state
            if len(orphans) != 1 or state.pending:
                raise StorageError("PENDING_PREFIX_CONFLICT")
            relative = orphans[0]
            data, identity = read_owned(transaction.root_fd, relative, 1048576)
            pending = validate_model(data, PendingOperation)
            if not self._valid_orphan(transaction.root_fd, relative, state):
                raise StorageError("PENDING_PREFIX_INVALID")
            transaction.owned_files[relative] = identity
            updates: dict[str, object] = {"pending": [pending]}
            if pending.kind == "attempt":
                updates.update(_orphan_attempt(state, pending))
            return transaction.commit(state.model_copy(update=updates))

    @contextmanager
    def mutation(
        self, expect_version: int, *, allow_orphans: bool = False
    ) -> Iterator[WorkspaceTransaction]:
        if type(expect_version) is not int or expect_version < 0:
            raise BenchError("EXPECTED_VERSION_INVALID")
        with self._locked(exclusive=True) as root_fd:
            state = self._load_state(root_fd, allow_orphans=allow_orphans)
            if state.version != expect_version:
                raise ConflictError("STATE_VERSION_CONFLICT")
            yield WorkspaceTransaction(self, root_fd, state)

    def read_bytes(self, relative_path: str, limit: int = 1048576) -> bytes:
        with self._locked(exclusive=False) as root_fd:
            state = self._load_state(root_fd)
            permitted = relative_path in {"owner.json", "state.json", "lock", *state.owned_files}
            intended = any(_pending_intent(item, relative_path) for item in state.pending)
            if not permitted and not intended:
                raise BenchError("OWNED_FILE_NOT_REGISTERED")
            data, identity = read_owned(root_fd, relative_path, limit)
            expected = state.owned_files.get(relative_path)
            if expected is not None and identity != expected:
                raise BenchError("OWNED_IMMUTABLE_DRIFT")
            return data

    def read_model(
        self, relative_path: str, model_type: type[ModelT], limit: int = 1048576
    ) -> ModelT:
        return validate_model(self.read_bytes(relative_path, limit), model_type, limit)

    @staticmethod
    def _write_state(root_fd: int, state: WorkspaceState, *, new: bool = False) -> None:
        data = canonical_bytes(state)
        if len(data) > STATE_LIMIT:
            raise BenchError("STATE_TOO_LARGE")
        if new:
            write_new(root_fd, "state.json", data)
            return
        temporary = f"state-{uuid4()}.tmp"
        write_new(root_fd, temporary, data)
        try:
            read_owned(root_fd, "state.json", STATE_LIMIT)
            os.replace(temporary, "state.json", src_dir_fd=root_fd, dst_dir_fd=root_fd)
            os.fsync(root_fd)
        except OSError as exc:
            raise StorageError("STATE_PUBLICATION_INCOMPLETE") from exc


def _utf8(data: bytes) -> None:
    try:
        data.decode("utf-8")
    except UnicodeError as exc:
        raise BenchError("INPUT_UTF8_REQUIRED") from exc


def _create_empty_root(path: Path) -> None:
    if path.exists():
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or list(path.iterdir()):
            raise BenchError("WORKSPACE_NEW_EMPTY_REQUIRED")
        path.chmod(0o700)
    else:
        path.mkdir(mode=0o700, parents=True)
    Workspace._location_guard(path)


def _acquire_lock(lock_fd: int, exclusive: bool) -> None:
    operation = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
    deadline = time.monotonic() + 5.0
    while True:
        try:
            fcntl.flock(lock_fd, operation | fcntl.LOCK_NB)
            return
        except BlockingIOError as exc:
            if time.monotonic() >= deadline:
                raise ConflictError("WORKSPACE_BUSY") from exc
            time.sleep(0.01)


def _pending_intent(operation: PendingOperation, relative: str) -> dict[str, object] | None:
    intents = operation.payload.get("file_intents")
    if not isinstance(intents, list):
        return None
    for intent in intents:
        if isinstance(intent, dict) and intent.get("relative_path") == relative:
            return dict(intent)
    return None


def _pending_file_matches(state: WorkspaceState, relative: str, data: bytes) -> bool:
    from bench.jsonio import bytes_sha256

    for operation in state.pending:
        intent = _pending_intent(operation, relative)
        if intent is not None:
            return intent.get("byte_length") == len(data) and intent.get("sha256") == bytes_sha256(
                data
            )
    return False


def _pending_cleanup_target(state: WorkspaceState, relative: str, identity: FileIdentity) -> bool:
    for operation in state.pending:
        if operation.kind != "cleanup":
            continue
        plan = operation.payload.get("plan")
        rows = plan.get("remove") if isinstance(plan, dict) else operation.payload.get("remove")
        if not isinstance(rows, list):
            continue
        for row in rows:
            if isinstance(row, dict) and row.get("relative_path") == relative:
                return row.get("identity") == identity.model_dump(mode="json")
    return False


def _orphan_attempt(state: WorkspaceState, pending: PendingOperation) -> dict[str, object]:
    attempt = Attempt.model_validate(pending.payload.get("attempt"))
    if attempt.attempt_id != pending.subject_id or state.frozen_plan is None:
        raise StorageError("PENDING_ATTEMPT_IDENTITY_INVALID")
    if pending.payload.get("operation") == "post_seal_receipts":
        if attempt not in state.attempts or pending.phase != "committed":
            raise StorageError("PENDING_RECEIPT_ATTEMPT_INVALID")
        return {}
    if attempt.slot not in state.frozen_plan.schedule or state.active_attempt_id is not None:
        raise StorageError("PENDING_ATTEMPT_SLOT_INVALID")
    if any(prior.attempt_id == attempt.attempt_id for prior in state.attempts):
        raise StorageError("PENDING_ATTEMPT_DUPLICATE")
    return {
        "attempts": [*state.attempts, attempt],
        "active_attempt_id": attempt.attempt_id,
        "consumed_launches": state.consumed_launches + 1,
        "consumed_retries": state.consumed_retries + int(attempt.retry_of is not None),
    }


def _verify_immutable_files(root_fd: int, state: WorkspaceState, actual: set[str]) -> None:
    for relative, identity in state.owned_files.items():
        if relative not in actual and _pending_cleanup_target(state, relative, identity):
            continue
        _, observed = read_owned(root_fd, relative, max(identity.byte_length, 1))
        if observed != identity:
            raise BenchError("OWNED_IMMUTABLE_DRIFT")


def _verify_directories(root_fd: int, state: WorkspaceState) -> None:
    actual = directory_inventory(root_fd)
    permitted = set(state.owned_directories) | _pending_parents(state)
    if set(actual) - permitted:
        raise BenchError("WORKSPACE_FOREIGN_DIRECTORY")
    for path, identity in state.owned_directories.items():
        if actual.get(path) != identity:
            raise BenchError("OWNED_DIRECTORY_DRIFT")


def _pending_parents(state: WorkspaceState) -> set[str]:
    result: set[str] = set()
    for pending in state.pending:
        rows = pending.payload.get("file_intents")
        if not isinstance(rows, list):
            continue
        for row in rows:
            result.update(_intent_parents(row))
    return result


def _intent_parents(row: object) -> set[str]:
    from bench.types import relative_path

    if not isinstance(row, dict):
        return set()
    relative = row.get("relative_path")
    if not isinstance(relative, str):
        return set()
    parts = relative_path(relative).split("/")[:-1]
    return {"/".join(parts[:index]) for index in range(1, len(parts) + 1)}
