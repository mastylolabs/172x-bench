"""New-only, finite-journal local bundles and exact forward recovery."""

import os
from datetime import UTC, datetime
from typing import cast
from uuid import uuid4

from bench.delivery_models import BundleFile, DeliveryProjection, ExportRecord, ExportSelection
from bench.delivery_projection import read_artifact, source_fingerprint, workspace_projection
from bench.exceptions import BenchError, ConflictError, StorageError
from bench.jsonio import bytes_sha256, canonical_bytes, digest
from bench.models import PendingOperation, WorkspaceState
from bench.paths import parent_descriptor, read_owned
from bench.presentation import markdown_records
from bench.types import JSONObject, JSONValue
from bench.workspace import Workspace, WorkspaceTransaction

EXPORT_LIMIT = 16 * 1024 * 1024


def render_markdown(projection: DeliveryProjection) -> bytes:
    """Every projected value is present as inert labeled data in logical section order."""
    sections = (
        (
            "Identity and evidence lane",
            {
                "schema_version": projection.schema_version,
                "projection_sha256": projection.projection_sha256,
                "bundle_id": projection.bundle_id,
                "workspace_id": projection.workspace_id,
                "plan_id": projection.plan_id,
                "state_version": projection.state_version,
                "observation_time_utc": projection.observation_time_utc,
                "command_outcome": projection.command_outcome,
                "evidence_lane": projection.evidence_lane,
                "identity": projection.identity,
            },
        ),
        ("Validity, coverage, critical findings and distributions", projection.comparison),
        ("Human review, baseline and decision", projection.human),
        ("Allowance, usage and cost uncertainties", projection.allowance),
        ("Provenance and opaque evidence references", projection.provenance),
        ("Explicitly selected data", projection.selected_data),
        ("Disclosure and limits", projection.disclosure),
        ("Cleanup consequences", projection.cleanup),
    )
    lines = [
        "# 172X Bench local report",
        "",
        "Export completion is an operation fact. Human acceptance remains separate.",
        "",
    ]
    for title, value in sections:
        lines.extend([f"## {title}", "", *markdown_records(cast(JSONValue, value)), ""])
    data = "\n".join(lines).encode("utf-8")
    if len(data) > EXPORT_LIMIT:
        raise BenchError("MARKDOWN_REPORT_TOO_LARGE")
    return data


def _file(name: str, data: bytes) -> BundleFile:
    return BundleFile(name=name, byte_length=len(data), sha256=bytes_sha256(data))


def _derivative(data: bytes, selection: ExportSelection, artifact_id: str) -> bytes:
    request = next(item for item in selection.derivatives if item.artifact_id == artifact_id)
    pieces: list[bytes] = []
    cursor = 0
    for redaction in sorted(request.redactions, key=lambda item: item.start_byte):
        if redaction.start_byte < cursor or redaction.end_byte > len(data):
            raise BenchError("REDACTION_RANGE_INVALID", artifact_id)
        pieces.extend([data[cursor : redaction.start_byte], redaction.replacement.encode("utf-8")])
        cursor = redaction.end_byte
    pieces.append(data[cursor:])
    result = b"".join(pieces)
    if len(result) > 67108864:
        raise BenchError("DERIVATIVE_TOO_LARGE", artifact_id)
    return result


def _raw_files(
    workspace: Workspace,
    state: WorkspaceState,
    selection: ExportSelection,
    derivative_ids: JSONObject,
) -> tuple[dict[str, bytes], list[JSONValue]]:
    files: dict[str, bytes] = {}
    references: list[JSONValue] = []
    for artifact_id in selection.raw_artifact_ids:
        files[f"raw/{artifact_id}"] = read_artifact(state, artifact_id, workspace.read_bytes)
    for request in selection.derivatives:
        derivative_id = derivative_ids[request.artifact_id]
        if not isinstance(derivative_id, str):
            raise BenchError("DERIVATIVE_ID_INVALID")
        data = read_artifact(state, request.artifact_id, workspace.read_bytes)
        derivative = _derivative(data, selection, request.artifact_id)
        files[f"derived/{derivative_id}"] = derivative
        references.append(
            {
                "artifact_id": derivative_id,
                "sha256": bytes_sha256(derivative),
                "byte_length": len(derivative),
                "origin": "redacted_derivative",
                "derivative_of": request.artifact_id,
                "original_sha256": request.sha256,
                "redaction_map": [item.model_dump(mode="json") for item in request.redactions],
                "limits": "Derived selected bytes; never the raw original.",
            }
        )
    return files, references


def _prepare(
    workspace: Workspace,
    state: WorkspaceState,
    selection: ExportSelection,
    bundle_id: str,
    observation_time: str,
    derivative_ids: JSONObject,
) -> tuple[dict[str, bytes], ExportRecord]:
    projection = workspace_projection(
        workspace, selection, state=state, bundle_id=bundle_id, observation_time=observation_time
    )
    files, derivatives = _raw_files(workspace, state, selection, derivative_ids)
    selected = dict(projection.selected_data)
    selected["derivatives"] = derivatives
    projection = projection.model_copy(update={"selected_data": selected})
    files["report.md"] = render_markdown(projection)
    files["comparison.json"] = canonical_bytes(projection)
    if len(files["comparison.json"]) > EXPORT_LIMIT:
        raise BenchError("DELIVERY_PROJECTION_TOO_LARGE")
    rendered = [_file(name, data) for name, data in sorted(files.items())]
    selection_hash = digest("bench.export-selection.v1", selection)
    bundle_hash = digest(
        "bench.bundle.v1",
        {
            "projection": projection.model_dump(mode="json"),
            "files": [item.model_dump() for item in rendered],
        },
    )
    manifest: JSONObject = {
        "schema_version": 1,
        "export_id": bundle_id,
        "bundle_sha256": bundle_hash,
        "projection_sha256": projection.projection_sha256,
        "selection_sha256": selection_hash,
        "profile_id": state.config.adapter_profile_id,
        "files": [item.model_dump(mode="json") for item in rendered],
        "acceptance": "not_implied",
        "original_sources": "not_written_by_bench",
    }
    files["manifest.json"] = canonical_bytes(manifest)
    files["complete"] = canonical_bytes(
        {
            "schema_version": 1,
            "export_id": bundle_id,
            "bundle_sha256": bundle_hash,
            "projection_sha256": projection.projection_sha256,
            "command_outcome": "fulfilled",
            "acceptance": "not_implied",
        }
    )
    record = ExportRecord(
        export_id=bundle_id,
        bundle_sha256=bundle_hash,
        projection_sha256=projection.projection_sha256,
        plan_id=projection.plan_id,
        frozen_state_version=state.version,
        observation_time_utc=observation_time,
        selection_sha256=selection_hash,
        files=[_file(name, data) for name, data in sorted(files.items())],
    )
    return files, record


class ExportService:
    def __init__(self, workspace: Workspace) -> None:
        self.workspace = workspace

    def preview(self) -> DeliveryProjection:
        return workspace_projection(self.workspace)

    def export(self, selection: ExportSelection, expect_version: int) -> ExportRecord:
        state = self.workspace.read()
        if state.version != expect_version:
            raise ConflictError("STATE_VERSION_CONFLICT")
        if state.pending or state.active_attempt_id:
            raise ConflictError("WORKSPACE_OPERATION_PENDING")
        bundle_id = str(uuid4())
        observation_time = datetime.now(UTC).isoformat()
        derivative_ids: JSONObject = {
            item.artifact_id: str(uuid4()) for item in selection.derivatives
        }
        files, record = _prepare(
            self.workspace, state, selection, bundle_id, observation_time, derivative_ids
        )
        pending = self._reserve(state, selection, files, record, derivative_ids)
        self._publish(pending, files, record, expect_version + 1)
        return record

    def _reserve(
        self,
        state: WorkspaceState,
        selection: ExportSelection,
        files: dict[str, bytes],
        record: ExportRecord,
        derivative_ids: JSONObject,
    ) -> PendingOperation:
        intents: list[JSONValue] = [
            {
                "relative_path": f"exports/{record.export_id}/{name}",
                "byte_length": len(data),
                "sha256": bytes_sha256(data),
            }
            for name, data in sorted(files.items())
        ]
        pending = PendingOperation(
            pending_id=str(uuid4()),
            kind="export",
            base_version=state.version,
            reserved_version=state.version + 1,
            subject_id=record.export_id,
            phase="reserved",
            payload={
                "source_fingerprint": source_fingerprint(state),
                "selection": selection.model_dump(mode="json"),
                "record": record.model_dump(mode="json"),
                "derivative_ids": derivative_ids,
                "file_intents": intents,
            },
        )
        if len(canonical_bytes(pending)) > 1048576:
            raise BenchError("EXPORT_PENDING_TOO_LARGE")
        with self.workspace.mutation(state.version) as transaction:
            if source_fingerprint(transaction.state) != source_fingerprint(state):
                raise ConflictError("EXPORT_SOURCE_CHANGED")
            _require_new_namespace(transaction.root_fd, record.export_id)
            reserved = transaction.state.model_copy(update={"pending": [pending]})
            # Every finite payload, parent directory and final record fits before publication.
            transaction.ensure_capacity(
                reserved, 512 * (len(intents) + 4) + len(canonical_bytes(record))
            )
            transaction.write_model(f"pending/{pending.pending_id}.json", pending)
            transaction.commit(reserved)
        return pending

    def _publish(
        self,
        pending: PendingOperation,
        files: dict[str, bytes],
        record: ExportRecord,
        expect_version: int,
    ) -> WorkspaceState:
        with self.workspace.mutation(expect_version, allow_orphans=True) as transaction:
            self._validate_pending(transaction.state, pending)
            order = [name for name in sorted(files) if name != "complete"]
            for name in order:
                _write_or_adopt(transaction, f"exports/{record.export_id}/{name}", files[name])
            # Index the sealed bytes before creating an export-complete marker.
            committed = transaction.commit(transaction.state)
        with self.workspace.mutation(committed.version, allow_orphans=True) as transaction:
            self._validate_pending(transaction.state, pending)
            _write_or_adopt(transaction, f"exports/{record.export_id}/complete", files["complete"])
            exports = [*transaction.state.exports, record.model_dump(mode="json")]
            remaining = [
                item for item in transaction.state.pending if item.pending_id != pending.pending_id
            ]
            return transaction.commit(
                transaction.state.model_copy(
                    update={
                        "exports": exports,
                        "pending": remaining,
                    }
                )
            )

    @staticmethod
    def _validate_pending(state: WorkspaceState, pending: PendingOperation) -> None:
        matches = [item for item in state.pending if item.pending_id == pending.pending_id]
        if (
            matches != [pending]
            or source_fingerprint(state) != pending.payload["source_fingerprint"]
        ):
            raise ConflictError("EXPORT_RECOVERY_SOURCE_CHANGED")

    def recover(self, expect_version: int) -> WorkspaceState:
        state = self.workspace.recover_intents(expect_version)
        pending = [item for item in state.pending if item.kind == "export"]
        if len(pending) != 1:
            raise BenchError("EXPORT_RECOVERY_SUBJECT_UNAVAILABLE")
        operation = pending[0]
        self._validate_pending(state, operation)
        selection = ExportSelection.model_validate(operation.payload["selection"])
        original_record = ExportRecord.model_validate(operation.payload["record"])
        derivative_ids = operation.payload["derivative_ids"]
        if not isinstance(derivative_ids, dict):
            raise BenchError("EXPORT_RECOVERY_INVENTORY_INVALID")
        frozen = state.model_copy(
            update={"version": original_record.frozen_state_version, "pending": []}
        )
        files, record = _prepare(
            self.workspace,
            frozen,
            selection,
            original_record.export_id,
            original_record.observation_time_utc,
            derivative_ids,
        )
        if record != original_record:
            raise BenchError("EXPORT_RECOVERY_RENDER_CHANGED")
        return self._publish(operation, files, record, state.version)


def _write_or_adopt(transaction: WorkspaceTransaction, relative: str, data: bytes) -> None:
    try:
        existing, identity = read_owned(transaction.root_fd, relative, max(len(data), 1))
    except FileNotFoundError:
        transaction.write_bytes(relative, data)
        return
    except OSError as exc:
        raise StorageError("EXPORT_PENDING_FILE_UNREADABLE") from exc
    if existing != data or identity.sha256 != bytes_sha256(data):
        raise StorageError(
            "EXPORT_PARTIAL_FILE_REFUSED",
            remedy="Preserve the pending bundle; inspect named recovery inventory.",
        )
    transaction.adopt_pending_file(relative)


def _require_new_namespace(root_fd: int, bundle_id: str) -> None:
    parent, name = parent_descriptor(root_fd, f"exports/{bundle_id}")
    try:
        try:
            os.stat(name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            return
        raise BenchError("EXPORT_NAMESPACE_COLLISION", bundle_id)
    finally:
        os.close(parent)
