"""Durable one-active-attempt scheduling with fresh retries and prefix recovery."""

import time
from datetime import UTC, datetime
from typing import cast
from uuid import uuid4

from bench.capacity import (
    POST_SEAL_INTENT_ALLOWANCE,
    POST_SEAL_RECEIPT_LIMIT,
    require_launch_capacity,
    require_payload_envelope,
)
from bench.cases import validate_case
from bench.exceptions import BenchError, ConflictError, StorageError
from bench.jsonio import bytes_sha256, canonical_bytes
from bench.models import (
    Artifact,
    ArtifactPayload,
    Attempt,
    AttemptResult,
    FrozenPlan,
    LogicalSlot,
    PendingOperation,
    WorkspaceState,
)
from bench.planning import _require_admission, build_preview
from bench.protocols import (
    AttemptContext,
    AttemptExecutor,
    ExecutionResult,
    PostSealExecutor,
    PreparedPostSealExecutor,
    PreparedRetirement,
)
from bench.types import JSONObject, JSONValue
from bench.workspace import Workspace, WorkspaceTransaction


class RunService:
    def __init__(self, workspace: Workspace, executor: AttemptExecutor) -> None:
        self.workspace = workspace
        self.executor = executor

    def run(
        self, expect_version: int, confirm_plan: str, retry_attempt: str | None = None
    ) -> WorkspaceState:
        state = self.workspace.read()
        _current_plan(state, self.executor, confirm_plan)
        if state.version != expect_version:
            raise ConflictError("STATE_VERSION_CONFLICT")
        slots = _remaining_slots(state, retry_attempt)
        deadline = time.monotonic() + state.config.allowance.batch_wall_seconds
        for slot in slots:
            if time.monotonic() + self.executor.profile.wall_seconds > deadline:
                break
            state, context = self._reserve(state.version, slot, retry_attempt, deadline)
            try:
                execution = self.executor.execute(context)
            except (BenchError, OSError, TimeoutError) as exc:
                execution = _failure(context, "failed_to_start", _safe_failure(exc))
            state = self._seal(state.version, context, execution)
            state = self._post_seal(state, context, execution)
            if state.active_attempt_id is not None:
                break
        return state

    def _post_seal(
        self, state: WorkspaceState, context: AttemptContext, execution: ExecutionResult
    ) -> WorkspaceState:
        retirement = next(
            (
                item
                for item in state.pending
                if item.payload.get("operation") == "post_seal_retirement"
            ),
            None,
        )
        if retirement is not None:
            return self._recover_retirement(state, retirement)
        if state.pending or not isinstance(self.executor, PostSealExecutor):
            return state
        payloads = self.executor.acknowledge_sealed(context, execution)
        if not payloads:
            return state
        records = _receipt_records(context, payloads)
        with self.workspace.mutation(state.version) as transaction:
            pending = _receipt_intent(transaction.state, context, records)
            transaction.write_model(f"pending/{pending.pending_id}.json", pending)
            state = transaction.commit(transaction.state.model_copy(update={"pending": [pending]}))
        with self.workspace.mutation(state.version) as transaction:
            for record, payload in zip(records, payloads, strict=True):
                transaction.write_bytes(record.relative_path, payload.data)
            return transaction.commit(
                transaction.state.model_copy(
                    update={"artifacts": [*transaction.state.artifacts, *records], "pending": []}
                )
            )

    def _reserve(
        self, expect_version: int, slot: LogicalSlot, retry_of: str | None, batch_deadline: float
    ) -> tuple[WorkspaceState, AttemptContext]:
        with self.workspace.mutation(expect_version) as transaction:
            state = transaction.state
            plan = _current_plan(state, self.executor, slot.plan_id)
            if state.pending or state.active_attempt_id is not None:
                raise BenchError("WORKSPACE_PENDING_RECOVERY_REQUIRED")
            _allowance(state, retry_of)
            require_launch_capacity(
                state,
                additional_bytes=POST_SEAL_INTENT_ALLOWANCE
                if isinstance(self.executor, PreparedPostSealExecutor)
                else 0,
            )
            case = validate_case(next(case for case in state.cases if case.case_id == slot.case_id))
            prior = [attempt for attempt in state.attempts if attempt.slot == slot]
            attempt = _new_attempt(
                slot, len(prior) + 1, retry_of, case.initial_snapshot.digest, plan
            )
            pending = _reserve_intent(state, attempt)
            transaction.write_model(f"pending/{pending.pending_id}.json", pending)
            next_state = transaction.commit(
                state.model_copy(
                    update={
                        "attempts": [*state.attempts, attempt],
                        "pending": [pending],
                        "active_attempt_id": attempt.attempt_id,
                        "consumed_launches": state.consumed_launches + 1,
                        "consumed_retries": state.consumed_retries + int(retry_of is not None),
                    }
                )
            )
            instruction, references = _copied_instructions(transaction, slot.side)
            context = AttemptContext(
                self.workspace.path,
                state.workspace_id,
                attempt,
                plan,
                case,
                instruction,
                references,
                min(batch_deadline, time.monotonic() + plan.profile.wall_seconds),
            )
            return next_state, context

    def _seal(
        self, expect_version: int, context: AttemptContext, execution: ExecutionResult
    ) -> WorkspaceState:
        _validate_execution(context, execution)
        prepared = None
        if execution.result.capture.teardown_verified and isinstance(
            self.executor, PreparedPostSealExecutor
        ):
            prepared = self.executor.prepare_sealed(context, execution)
        result_bytes = canonical_bytes(execution.result)
        if len(result_bytes) + sum(len(payload.data) for payload in execution.artifacts) > 67108864:
            raise BenchError("ATTEMPT_ARTIFACT_BOUND")
        result_id = str(uuid4())
        files = [
            (f"attempts/{context.attempt.attempt_id}/artifacts/{payload.artifact_id}", payload.data)
            for payload in execution.artifacts
        ]
        result_path = f"attempts/{context.attempt.attempt_id}/artifacts/{result_id}"
        files.append((result_path, result_bytes))
        with self.workspace.mutation(expect_version) as transaction:
            state = transaction.state
            _active_attempt(state, context.attempt.attempt_id)
            records = _artifact_records(context, execution, result_id)
            _retained_payload_count(state, context, records)
            pending = _seal_intent(state, context, records, result_id, files, prepared)
            state = transaction.commit(state.model_copy(update={"pending": [pending]}))
        with self.workspace.mutation(state.version) as transaction:
            artifact_records = _write_execution(
                transaction, context, execution, result_id, result_path
            )
            next_state = _publish_result(
                transaction.state,
                execution.result,
                result_id,
                bytes_sha256(result_bytes),
                artifact_records,
            )
            return transaction.commit(next_state)

    def cancel(self, attempt_id: str, expect_version: int) -> WorkspaceState:
        state = self.workspace.read()
        if state.version != expect_version:
            raise ConflictError("STATE_VERSION_CONFLICT")
        _active_attempt(state, attempt_id)
        context = self._recovery_context(state, attempt_id)
        execution = self.executor.cancel(context)
        return self._post_seal(self._seal(expect_version, context, execution), context, execution)

    def recover(self, expect_version: int) -> WorkspaceState:
        state = self.workspace.read()
        if state.version != expect_version:
            raise ConflictError("STATE_VERSION_CONFLICT")
        if not state.pending:
            return state
        pending = next((item for item in state.pending if item.kind == "attempt"), None)
        if pending is None:
            return state  # Other owning services recover their finite operation kinds.
        if pending.payload.get("operation") == "post_seal_receipts":
            return self._recover_receipts(state, pending)
        if pending.payload.get("operation") == "post_seal_retirement":
            return self._recover_retirement(state, pending)
        if pending.phase == "sealed":
            return self._recover_sealed(state, pending)
        context = self._recovery_context(state, pending.subject_id)
        execution = self.executor.recover(context)
        return self._post_seal(self._seal(expect_version, context, execution), context, execution)

    def _recover_retirement(
        self, state: WorkspaceState, pending: PendingOperation
    ) -> WorkspaceState:
        if not isinstance(self.executor, PreparedPostSealExecutor):
            raise StorageError("POST_SEAL_EXECUTOR_UNAVAILABLE", pending.pending_id)
        context = self._recovery_context(state, pending.subject_id)
        intent, record, payload = _prepared_receipt(pending)
        if intent.get("sealed_result_sha256") != context.attempt.result_sha256:
            raise StorageError("POST_SEAL_RESULT_IDENTITY_MISMATCH", pending.pending_id)
        with self.workspace.mutation(state.version) as transaction:
            self.executor.acknowledge_prepared(context, intent)
            try:
                identity = transaction.adopt_pending_file(record.relative_path)
            except FileNotFoundError:
                identity = transaction.write_bytes(record.relative_path, payload)
            if identity.byte_length != record.byte_length or identity.sha256 != record.sha256:
                raise StorageError("PENDING_RECEIPT_IDENTITY_MISMATCH", pending.pending_id)
            return transaction.commit(
                transaction.state.model_copy(
                    update={"artifacts": [*transaction.state.artifacts, record], "pending": []}
                )
            )

    def _recover_receipts(self, state: WorkspaceState, pending: PendingOperation) -> WorkspaceState:
        rows = pending.payload.get("artifacts")
        if not isinstance(rows, list):
            raise StorageError("PENDING_RECEIPT_INVENTORY_INVALID", pending.pending_id)
        records = [Artifact.model_validate(row) for row in rows]
        with self.workspace.mutation(state.version) as transaction:
            for record in records:
                try:
                    identity = transaction.adopt_pending_file(record.relative_path)
                except OSError as exc:
                    raise StorageError(
                        "PENDING_RECEIPT_INCOMPLETE",
                        pending.pending_id,
                        "Preserve the sealed result and pending receipt inventory; "
                        "inspect recovery.",
                    ) from exc
                if identity.byte_length != record.byte_length or identity.sha256 != record.sha256:
                    raise StorageError("PENDING_RECEIPT_IDENTITY_MISMATCH", pending.pending_id)
            return transaction.commit(
                state.model_copy(update={"artifacts": [*state.artifacts, *records], "pending": []})
            )

    def _recover_sealed(self, state: WorkspaceState, pending: PendingOperation) -> WorkspaceState:
        result_path = pending.payload.get("result_relative_path")
        result_id = pending.payload.get("result_artifact_id")
        if not isinstance(result_path, str) or not isinstance(result_id, str):
            raise StorageError("SEALED_RESULT_ID_INVALID")
        try:
            result = self.workspace.read_model(result_path, AttemptResult, 67108864)
        except StorageError as exc:
            raise StorageError(
                "SEALED_RESULT_INCOMPLETE", remedy="Retain pending prefix; inspect recovery."
            ) from exc
        with self.workspace.mutation(state.version) as transaction:
            artifacts = _adopt_sealed_artifacts(transaction, pending, result)
            recovered = _publish_result(
                state, result, result_id, bytes_sha256(canonical_bytes(result)), artifacts
            )
            published = transaction.commit(recovered)
        if (
            published.pending
            and published.pending[0].payload.get("operation") == "post_seal_retirement"
        ):
            return self._recover_retirement(published, published.pending[0])
        return published

    def _recovery_context(self, state: WorkspaceState, attempt_id: str) -> AttemptContext:
        attempt = next((item for item in state.attempts if item.attempt_id == attempt_id), None)
        if attempt is None or state.frozen_plan is None:
            raise BenchError("ATTEMPT_UNKNOWN")
        case = validate_case(
            next(case for case in state.cases if case.case_id == attempt.slot.case_id)
        )
        inputs = {artifact.kind: artifact for artifact in state.artifacts}
        instruction = self.workspace.read_bytes(
            inputs[f"input:{attempt.slot.side}"].relative_path, 65536
        ).decode("utf-8")
        return AttemptContext(
            self.workspace.path,
            state.workspace_id,
            attempt,
            state.frozen_plan,
            case,
            instruction,
            (),
            time.monotonic() + 60,
        )


def _current_plan(
    state: WorkspaceState, executor: AttemptExecutor, confirm_plan: str
) -> FrozenPlan:
    _require_admission(state, executor.profile)
    plan = state.frozen_plan
    if plan is None or plan.plan_id != confirm_plan:
        raise BenchError("FROZEN_PLAN_CONFIRMATION_REQUIRED")
    current = build_preview(state, executor.profile)
    if current.plan_id != plan.plan_id:
        raise BenchError("FROZEN_PLAN_STALE")
    return plan


def _remaining_slots(state: WorkspaceState, retry_attempt: str | None) -> list[LogicalSlot]:
    assert state.frozen_plan is not None
    if retry_attempt is not None:
        return [_retry_slot(state, retry_attempt)]
    used = [attempt.slot for attempt in state.attempts]
    return [slot for slot in state.frozen_plan.schedule if slot not in used]


def _allowance(state: WorkspaceState, retry_of: str | None) -> None:
    allowance = state.config.allowance
    if state.consumed_launches >= allowance.max_launch_attempts or state.consumed_launches >= 500:
        raise BenchError("LAUNCH_ALLOWANCE_EXHAUSTED")
    if retry_of is not None and state.consumed_retries >= allowance.max_retry_attempts:
        raise BenchError("RETRY_ALLOWANCE_EXHAUSTED")


def _copied_instructions(
    transaction: WorkspaceTransaction, side: str
) -> tuple[str, tuple[tuple[str, bytes], ...]]:
    from bench.paths import read_owned

    inputs = {artifact.kind: artifact for artifact in transaction.state.artifacts}
    instruction = read_owned(transaction.root_fd, inputs[f"input:{side}"].relative_path, 65536)[0]
    references = tuple(
        (kind, read_owned(transaction.root_fd, artifact.relative_path, 65536)[0])
        for kind, artifact in inputs.items()
        if kind.startswith(f"reference:{side}:")
    )
    return instruction.decode("utf-8"), references


def _active_attempt(state: WorkspaceState, attempt_id: str) -> None:
    if state.active_attempt_id != attempt_id or not any(
        item.subject_id == attempt_id for item in state.pending
    ):
        raise ConflictError("ACTIVE_ATTEMPT_MISMATCH")


def _validate_execution(context: AttemptContext, execution: ExecutionResult) -> None:
    result = execution.result
    if result.attempt_id != context.attempt.attempt_id or result.origin != context.attempt.origin:
        raise BenchError("EXECUTION_ID_OR_LANE_MISMATCH")
    require_payload_envelope(
        execution.artifacts, context.plan.profile.max_artifacts_per_attempt - 1
    )
    if sum(len(payload.data) for payload in execution.artifacts) > 67108864:
        raise BenchError("ATTEMPT_ARTIFACT_BOUND")
    _validate_capture_closure(result)
    _validate_artifact_references(execution)


def _validate_artifact_references(execution: ExecutionResult) -> None:
    payloads = {item.artifact_id: item for item in execution.artifacts}
    raw_ids = execution.result.capture.raw_artifact_ids
    if len(raw_ids) != len(set(raw_ids)) or not set(raw_ids) <= payloads.keys():
        raise BenchError("CAPTURE_ARTIFACT_REFERENCE_INVALID")
    for request in execution.result.tool_requests:
        if request.raw_artifact_id is None:
            continue
        payload = payloads.get(request.raw_artifact_id)
        if payload is None or bytes_sha256(payload.data) != request.raw_sha256:
            raise BenchError("TOOL_REQUEST_ARTIFACT_REFERENCE_INVALID")


def _reserve_intent(state: WorkspaceState, attempt: Attempt) -> PendingOperation:
    return PendingOperation(
        pending_id=str(uuid4()),
        kind="attempt",
        base_version=state.version,
        reserved_version=state.version + 1,
        subject_id=attempt.attempt_id,
        phase="reserved",
        payload={"attempt": cast(JSONValue, attempt.model_dump(mode="json")), "file_intents": []},
    )


def _seal_intent(
    state: WorkspaceState,
    context: AttemptContext,
    records: list[Artifact],
    result_id: str,
    files: list[tuple[str, bytes]],
    prepared: PreparedRetirement | None = None,
) -> PendingOperation:
    return state.pending[0].model_copy(
        update={
            "phase": "sealed",
            "payload": {
                "attempt": cast(JSONValue, context.attempt.model_dump(mode="json")),
                "result_artifact_id": result_id,
                "result_relative_path": records[-1].relative_path,
                "result_sha256": records[-1].sha256,
                "artifact_metadata": [
                    [record.kind, record.origin, record.content_trust] for record in records
                ],
                "file_intents": [
                    {"relative_path": path, "byte_length": len(data), "sha256": bytes_sha256(data)}
                    for path, data in files
                ],
                "post_seal": _prepared_data(context, prepared),
            },
        }
    )


def _adopt_sealed_artifacts(
    transaction: WorkspaceTransaction, pending: PendingOperation, result: AttemptResult
) -> list[Artifact]:
    rows = pending.payload.get("file_intents")
    metadata = pending.payload.get("artifact_metadata")
    if not isinstance(rows, list) or not isinstance(metadata, list) or len(rows) != len(metadata):
        raise StorageError("SEALED_FILE_INVENTORY_INVALID", pending.pending_id)
    records = []
    for row, details in zip(rows, metadata, strict=True):
        relative = _sealed_relative(row)
        if not isinstance(details, list) or len(details) != 3:
            raise StorageError("SEALED_ARTIFACT_METADATA_INVALID", pending.pending_id)
        identity = transaction.adopt_pending_file(relative)
        records.append(
            Artifact.model_validate(
                {
                    "artifact_id": relative.rsplit("/", 1)[1],
                    "relative_path": relative,
                    "kind": details[0],
                    "origin": details[1],
                    "content_trust": details[2],
                    "byte_length": identity.byte_length,
                    "sha256": identity.sha256,
                    "attempt_id": result.attempt_id,
                    "plan_id": transaction.state.frozen_plan.plan_id
                    if transaction.state.frozen_plan
                    else None,
                }
            )
        )
    return records


def _artifact_records(
    context: AttemptContext, execution: ExecutionResult, result_id: str
) -> list[Artifact]:
    payloads = [
        *execution.artifacts,
        ArtifactPayload(
            result_id,
            "attempt_result",
            canonical_bytes(execution.result),
            execution.result.origin,
            "trusted_control_fact",
        ),
    ]
    return [
        Artifact(
            artifact_id=payload.artifact_id,
            relative_path=f"attempts/{context.attempt.attempt_id}/artifacts/{payload.artifact_id}",
            kind=payload.kind,
            byte_length=len(payload.data),
            sha256=bytes_sha256(payload.data),
            origin=payload.origin,
            content_trust=payload.content_trust,
            attempt_id=context.attempt.attempt_id,
            plan_id=context.plan.plan_id,
        )
        for payload in payloads
    ]


def _write_execution(
    transaction: WorkspaceTransaction,
    context: AttemptContext,
    execution: ExecutionResult,
    result_id: str,
    result_path: str,
) -> list[Artifact]:
    artifacts = _artifact_records(context, execution, result_id)
    data = [payload.data for payload in execution.artifacts] + [canonical_bytes(execution.result)]
    assert artifacts[-1].relative_path == result_path
    for record, raw in zip(artifacts, data, strict=True):
        if record.relative_path not in transaction.owned_files:
            transaction.write_bytes(record.relative_path, raw)
            continue
        existing = next(
            (
                item
                for item in transaction.state.artifacts
                if item.artifact_id == record.artifact_id
            ),
            None,
        )
        identity = transaction.owned_files[record.relative_path]
        if (
            existing != record
            or identity.sha256 != record.sha256
            or identity.byte_length != len(raw)
        ):
            raise StorageError("RECOVERY_ARTIFACT_IDENTITY_MISMATCH")
    return artifacts


def _retained_payload_count(
    state: WorkspaceState, context: AttemptContext, records: list[Artifact]
) -> None:
    ids = {
        item.artifact_id
        for item in [*state.artifacts, *records]
        if item.attempt_id == context.attempt.attempt_id
        and item.kind not in {"attempt_result", "runtime_retirement", "runtime_retirement_receipt"}
    }
    if len(ids) >= context.plan.profile.max_artifacts_per_attempt:
        raise StorageError(
            "RECOVERY_ARTIFACT_COUNT_BOUND",
            context.attempt.attempt_id,
            "Preserve the exact sealed prefix; inspect the bounded runtime inventory.",
        )


def _publish_result(
    state: WorkspaceState,
    result: AttemptResult,
    result_id: str,
    result_hash: str,
    artifacts: list[Artifact],
) -> WorkspaceState:
    attempts = [
        attempt.model_copy(
            update={
                "process": result.process,
                "result_artifact_id": result_id,
                "result_sha256": result_hash,
            }
        )
        if attempt.attempt_id == result.attempt_id
        else attempt
        for attempt in state.attempts
    ]
    unknown = result.process == "termination_unknown" or not result.capture.teardown_verified
    pending = (
        [
            item.model_copy(
                update={
                    "phase": "incomplete",
                    "payload": {**item.payload, "file_intents": [], "artifact_metadata": []},
                }
            )
            for item in state.pending
        ]
        if unknown
        else _retirement_intent(state, result, attempts)
    )
    return state.model_copy(
        update={
            "attempts": attempts,
            "artifacts": [
                *state.artifacts,
                *(
                    item
                    for item in artifacts
                    if item.artifact_id not in {old.artifact_id for old in state.artifacts}
                ),
            ],
            "active_attempt_id": result.attempt_id if unknown else None,
            "pending": pending,
        }
    )


def _prepared_data(
    context: AttemptContext, prepared: PreparedRetirement | None
) -> JSONObject | None:
    if prepared is None:
        return None
    record = _receipt_records(context, (prepared.receipt,))[0]
    value: JSONObject = {
        "intent": prepared.intent,
        "receipt_hex": prepared.receipt.data.hex(),
        "artifact": cast(JSONValue, record.model_dump(mode="json")),
    }
    if len(canonical_bytes(value)) > POST_SEAL_INTENT_ALLOWANCE:
        raise BenchError("POST_SEAL_MANIFEST_BOUND")
    return value


def _retirement_intent(
    state: WorkspaceState, result: AttemptResult, attempts: list[Attempt]
) -> list[PendingOperation]:
    source = state.pending[0]
    prepared = source.payload.get("post_seal")
    if not isinstance(prepared, dict):
        return []
    attempt = next(item for item in attempts if item.attempt_id == result.attempt_id)
    record = Artifact.model_validate(prepared.get("artifact"))
    return [
        source.model_copy(
            update={
                "phase": "committed",
                "payload": {
                    "operation": "post_seal_retirement",
                    "attempt": cast(JSONValue, attempt.model_dump(mode="json")),
                    "post_seal": prepared,
                    "file_intents": [
                        {
                            "relative_path": record.relative_path,
                            "byte_length": record.byte_length,
                            "sha256": record.sha256,
                        }
                    ],
                },
            }
        )
    ]


def _prepared_receipt(pending: PendingOperation) -> tuple[JSONObject, Artifact, bytes]:
    prepared = pending.payload.get("post_seal")
    if not isinstance(prepared, dict) or not isinstance(prepared.get("intent"), dict):
        raise StorageError("PENDING_RETIREMENT_INVENTORY_INVALID", pending.pending_id)
    value = prepared.get("receipt_hex")
    if not isinstance(value, str) or len(value) > 2097152:
        raise StorageError("PENDING_RETIREMENT_RECEIPT_INVALID", pending.pending_id)
    try:
        payload = bytes.fromhex(value)
    except ValueError as exc:
        raise StorageError("PENDING_RETIREMENT_RECEIPT_INVALID", pending.pending_id) from exc
    record = Artifact.model_validate(prepared.get("artifact"))
    _receipt_identity(pending, record, payload)
    return cast(JSONObject, prepared["intent"]), record, payload


def _receipt_identity(pending: PendingOperation, record: Artifact, payload: bytes) -> None:
    relative = f"attempts/{pending.subject_id}/artifacts/{record.artifact_id}"
    if record.relative_path != relative or record.kind != "runtime_retirement":
        raise StorageError("PENDING_RETIREMENT_RECEIPT_INVALID", pending.pending_id)
    if record.attempt_id != pending.subject_id or bytes_sha256(payload) != record.sha256:
        raise StorageError("PENDING_RECEIPT_IDENTITY_MISMATCH", pending.pending_id)
    if len(payload) != record.byte_length:
        raise StorageError("PENDING_RECEIPT_IDENTITY_MISMATCH", pending.pending_id)


def _failure(context: AttemptContext, process: str, reason: str) -> ExecutionResult:
    result = AttemptResult.model_validate(
        {
            "attempt_id": context.attempt.attempt_id,
            "process": process,
            "capture": {
                "complete": False,
                "channels": {},
                "raw_artifact_ids": [],
                "terminal_observed": False,
                "quiescence_verified": False,
                "teardown_verified": False,
                "reasons": [reason],
            },
            "final_snapshot": None,
            "elapsed_seconds": 0.0,
            "origin": context.attempt.origin,
        }
    )
    return ExecutionResult(result)


def _safe_failure(error: BaseException) -> str:
    return error.code if isinstance(error, BenchError) else "EXECUTOR_FAILED"


def _retry_slot(state: WorkspaceState, retry_attempt: str) -> LogicalSlot:
    prior = next(
        (attempt for attempt in state.attempts if attempt.attempt_id == retry_attempt), None
    )
    if prior is None:
        raise BenchError("RETRY_ATTEMPT_UNKNOWN")
    if state.active_attempt_id is not None or state.pending:
        raise BenchError("WORKSPACE_PENDING_RECOVERY_REQUIRED")
    return prior.slot


def _validate_capture_closure(result: AttemptResult) -> None:
    closure = (
        result.capture.terminal_observed
        and result.capture.quiescence_verified
        and result.capture.teardown_verified
        and result.final_snapshot is not None
        and result.final_snapshot.complete
    )
    if result.capture.complete and not closure:
        raise BenchError("CAPTURE_COMPLETENESS_CONTRADICTORY")


def _sealed_relative(row: JSONValue) -> str:
    if not isinstance(row, dict) or not isinstance(row.get("relative_path"), str):
        raise StorageError("SEALED_FILE_INVENTORY_INVALID")
    return cast(str, row["relative_path"])


def _new_attempt(
    slot: LogicalSlot,
    attempt_number: int,
    retry_of: str | None,
    initial_digest: str,
    plan: FrozenPlan,
) -> Attempt:
    return Attempt(
        attempt_id=str(uuid4()),
        slot=slot,
        attempt_number=attempt_number,
        retry_of=retry_of,
        reserved_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        process="reserved",
        initial_snapshot_digest=initial_digest,
        origin="synthetic_simulation"
        if plan.profile.lane == "synthetic_simulation"
        else "bench_observed",
    )


def _receipt_records(
    context: AttemptContext, payloads: tuple[ArtifactPayload, ...]
) -> list[Artifact]:
    require_payload_envelope(payloads, POST_SEAL_RECEIPT_LIMIT)
    if sum(len(payload.data) for payload in payloads) > 1048576:
        raise BenchError("POST_SEAL_RECEIPT_BOUND")
    return [
        Artifact(
            artifact_id=payload.artifact_id,
            relative_path=f"attempts/{context.attempt.attempt_id}/artifacts/{payload.artifact_id}",
            kind=payload.kind,
            byte_length=len(payload.data),
            sha256=bytes_sha256(payload.data),
            origin=payload.origin,
            content_trust=payload.content_trust,
            attempt_id=context.attempt.attempt_id,
            plan_id=context.plan.plan_id,
        )
        for payload in payloads
    ]


def _receipt_intent(
    state: WorkspaceState, context: AttemptContext, records: list[Artifact]
) -> PendingOperation:
    attempt = next(item for item in state.attempts if item.attempt_id == context.attempt.attempt_id)
    return PendingOperation(
        pending_id=str(uuid4()),
        kind="attempt",
        base_version=state.version,
        reserved_version=state.version + 1,
        subject_id=attempt.attempt_id,
        phase="committed",
        payload={
            "operation": "post_seal_receipts",
            "attempt": cast(JSONValue, attempt.model_dump(mode="json")),
            "artifacts": cast(JSONValue, [record.model_dump(mode="json") for record in records]),
            "file_intents": [
                {
                    "relative_path": record.relative_path,
                    "byte_length": record.byte_length,
                    "sha256": record.sha256,
                }
                for record in records
            ],
        },
    )
