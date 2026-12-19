"""Descriptor-bound deletion with durable invalidation and exact-prefix recovery."""

import os
from datetime import UTC, datetime
from typing import cast
from uuid import uuid4

from bench.exceptions import BenchError, ConflictError, StorageError
from bench.jsonio import bytes_sha256, canonical_bytes, digest, validate_model
from bench.models import Allowance, CaseRef, InstructionSet, PendingOperation, WorkspaceState
from bench.paths import parent_descriptor, read_owned
from bench.retention_models import (
    CleanupPlan,
    CleanupReceipt,
    CleanupRow,
    CleanupSelection,
    CleanupTarget,
    CleanupVerification,
)
from bench.types import JSONObject, JSONValue
from bench.workspace import STATE_LIMIT, Workspace, WorkspaceTransaction

LIMITATIONS = [
    "Verifies only the named local owned copies and retained inventory.",
    "Does not erase backups, provider logs, shared resources or original caller files.",
    "Protected controls and immutable receipts remain; no secure-erasure promise.",
]


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _selected_paths(state: WorkspaceState, selection: CleanupSelection, root_fd: int) -> set[str]:
    if selection.whole_workspace:
        protected = {str(r.get("plan_relative_path")) for r in state.receipts}
        return {
            path
            for path in state.owned_files
            if not path.startswith("receipts/") and path not in protected
        }
    artifacts = {a.artifact_id: a for a in state.artifacts}
    human = {
        str(r.get("record_id")): r
        for r in [*state.human_reviews, *state.baselines, *state.decisions]
    }
    exports = {str(r.get("export_id")): r for r in state.exports}
    _selection_ids(selection, set(artifacts), set(human), set(exports))
    result = {artifacts[key].relative_path for key in selection.artifact_ids}
    result.update(_record_paths(state, selection, human))
    _selected_owned(state, result)
    subjects = set(selection.human_record_ids) | set(selection.export_ids)
    subjects.update(_artifact_record_ids(human, selection.artifact_ids))
    result.update(_historical_journals(state, subjects, root_fd))
    return result


def _record_paths(
    state: WorkspaceState, selection: CleanupSelection, human: dict[str, JSONObject]
) -> set[str]:
    result = {str(human[key].get("relative_path")) for key in selection.human_record_ids}
    for key in selection.export_ids:
        result.update(path for path in state.owned_files if path.startswith(f"exports/{key}/"))
    return result


def _artifact_record_ids(human: dict[str, JSONObject], artifact_ids: list[str]) -> set[str]:
    return {
        str(record.get("record_id"))
        for record in human.values()
        if record.get("artifact_id") in artifact_ids
    }


def _selection_ids(
    selection: CleanupSelection, artifacts: set[str], human: set[str], exports: set[str]
) -> None:
    groups = (
        (selection.artifact_ids, artifacts, "CLEANUP_ARTIFACT_UNKNOWN"),
        (selection.human_record_ids, human, "CLEANUP_HUMAN_RECORD_UNKNOWN"),
        (selection.export_ids, exports, "CLEANUP_EXPORT_UNKNOWN"),
    )
    for selected, available, code in groups:
        if not set(selected) <= available:
            raise BenchError(code)


def _selected_owned(state: WorkspaceState, paths: set[str]) -> None:
    if not paths <= state.owned_files.keys():
        raise BenchError("CLEANUP_TARGET_NOT_CURRENTLY_OWNED")
    if any(path.startswith("receipts/") for path in paths):
        raise BenchError("CLEANUP_PROTECTED_CONTROL")


def _historical_journals(state: WorkspaceState, subjects: set[str], root_fd: int) -> set[str]:
    result: set[str] = set()
    for path in state.owned_files:
        if path.startswith("pending/"):
            data, _ = read_owned(root_fd, path, 8 * 1024 * 1024)
            journal = validate_model(data, PendingOperation, 8 * 1024 * 1024)
            if journal.kind in ("record", "export") and journal.subject_id in subjects:
                result.add(path)
    return result


def _invalidations(state: WorkspaceState, paths: set[str]) -> list[str]:
    artifacts = {a.artifact_id for a in state.artifacts if a.relative_path in paths}
    attempts = {
        a.attempt_id for a in state.artifacts if a.artifact_id in artifacts and a.attempt_id
    }
    grades = {
        g.grade_id
        for g in state.grades
        if g.attempt_id in attempts or set(g.evidence_ids) & artifacts
    }
    reviews = _review_invalidations(state, artifacts, attempts)
    actions = _action_invalidations(state, artifacts | grades | reviews)
    exports = _export_invalidations(state, paths)
    return sorted(artifacts | attempts | grades | reviews | actions | exports)


def _review_invalidations(
    state: WorkspaceState, artifacts: set[str], attempts: set[str]
) -> set[str]:
    return {
        str(r.get("record_id"))
        for r in state.human_reviews
        if r.get("attempt_id") in attempts or r.get("artifact_id") in artifacts
    }


def _action_invalidations(state: WorkspaceState, dependencies: set[str]) -> set[str]:
    if not dependencies:
        return set()
    return {str(r.get("record_id")) for r in [*state.baselines, *state.decisions]}


def _export_invalidations(state: WorkspaceState, paths: set[str]) -> set[str]:
    return {
        str(r.get("export_id"))
        for r in state.exports
        if any(path.startswith(f"exports/{r.get('export_id')}/") for path in paths)
    }


def _quiescent(state: WorkspaceState) -> None:
    if state.active_attempt_id or state.pending:
        raise BenchError("CLEANUP_REQUIRES_QUIESCENT_WORKSPACE")
    if any(
        a.process in ("reserved", "starting", "running", "stopping", "termination_unknown")
        for a in state.attempts
    ):
        raise BenchError("CLEANUP_RUNTIME_QUIESCENCE_UNKNOWN")


def _plan(state: WorkspaceState, selection: CleanupSelection, root_fd: int) -> CleanupPlan:
    _quiescent(state)
    root = os.fstat(root_fd)
    paths = _selected_paths(state, selection, root_fd)
    remove = [CleanupTarget(relative_path=p, identity=state.owned_files[p]) for p in sorted(paths)]
    retain = [
        CleanupTarget(relative_path=p, identity=i)
        for p, i in sorted(state.owned_files.items())
        if p not in paths
    ]
    values = {
        "workspace_id": state.workspace_id,
        "base_version": state.version,
        "root_device": root.st_dev,
        "root_inode": root.st_ino,
        "selection": selection,
        "remove": remove,
        "retain": retain,
        "invalidated_ids": _invalidations(state, paths),
        "control_sha256": digest("bench-cleanup-control-v1", state),
    }
    provisional = CleanupPlan.model_validate({"plan_id": "0" * 64, **values})
    identity = digest("bench-cleanup-plan-v1", provisional, exclude=("plan_id",))
    return provisional.model_copy(update={"plan_id": identity})


def _row(path: str, status: str, reason: str) -> CleanupRow:
    return CleanupRow.model_validate(
        {"relative_path": path, "status": status, "observed_at": _now(), "reason": reason}
    )


def _remove(transaction: WorkspaceTransaction, target: CleanupTarget) -> CleanupRow:
    try:
        _, observed = read_owned(transaction.root_fd, target.relative_path, 64 * 1024 * 1024)
    except FileNotFoundError:
        transaction.owned_files.pop(target.relative_path, None)
        return _row(
            target.relative_path, "already_absent_verified", "Exact pending deletion prefix."
        )
    if observed != target.identity:
        raise BenchError("CLEANUP_TARGET_DRIFT", target.relative_path)
    parent, name = parent_descriptor(transaction.root_fd, target.relative_path)
    try:
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if (info.st_dev, info.st_ino, info.st_size) != (
            observed.device,
            observed.inode,
            observed.byte_length,
        ):
            raise BenchError("CLEANUP_TARGET_DRIFT", target.relative_path)
        os.unlink(name, dir_fd=parent)
        os.fsync(parent)
        try:
            os.stat(name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            transaction.owned_files.pop(target.relative_path, None)
            return _row(target.relative_path, "removed", "Unlinked and verified absent.")
        raise StorageError("CLEANUP_ABSENCE_NOT_VERIFIED")
    finally:
        os.close(parent)


def _remove_targets(transaction: WorkspaceTransaction, plan: CleanupPlan) -> list[CleanupRow]:
    rows: list[CleanupRow] = []
    failed = False
    for target in plan.remove:
        if failed:
            rows.append(_row(target.relative_path, "not_attempted", "Earlier deletion failed."))
            continue
        try:
            rows.append(_remove(transaction, target))
        except (OSError, StorageError):
            rows.append(_row(target.relative_path, "failed", "Filesystem operation incomplete."))
            failed = True
    return rows


def _next_pending(pending: PendingOperation, receipt: CleanupReceipt) -> list[PendingOperation]:
    if not receipt.pending:
        return []
    return [_reset_pending(pending)]


def _reset_pending(pending: PendingOperation) -> PendingOperation:
    payload = {
        key: value
        for key, value in pending.payload.items()
        if key not in ("receipt_relative_path", "file_intents")
    }
    return pending.model_copy(
        update={"subject_id": str(uuid4()), "phase": "reserved", "payload": payload}
    )


def _tombstone(state: WorkspaceState) -> WorkspaceState:
    instruction = InstructionSet(
        text_file="retired", revision=None, revision_unavailable_reason="Workspace retired."
    )
    config = state.config.model_copy(
        update={
            "objective_label": "Retired workspace",
            "objective_text": "Owned contents removed; immutable digest receipts remain.",
            "baseline": instruction,
            "candidate": instruction,
            "cases": [CaseRef(case_id="retired")],
            "approved_input_inventory": [],
            "configured_model_id": "unavailable",
            "adapter_profile_id": "codex-dynamic-product-v1",
            "allowance": Allowance(),
        }
    )
    return state.model_copy(
        update={
            "config": config,
            "cases": [],
            "frozen_plan": None,
            "attempts": [],
            "grades": [],
            "human_reviews": [],
            "baselines": [],
            "decisions": [],
            "exports": [],
            "artifacts": [],
        }
    )


def _mark_artifacts(state: WorkspaceState, plan: CleanupPlan, paths: set[str]) -> WorkspaceState:
    artifacts = [
        a.model_copy(update={"availability": "deleted"}) if a.relative_path in paths else a
        for a in state.artifacts
    ]
    groups: JSONObject = {}
    for name in ("human_reviews", "baselines", "decisions", "exports"):
        records = cast(list[JSONObject], getattr(state, name))
        groups[name] = cast(
            list[JSONValue],
            [
                dict(record, availability="deleted")
                if record.get("relative_path") in paths
                or any(path.startswith(f"exports/{record.get('export_id')}/") for path in paths)
                else record
                for record in records
            ],
        )
    return state.model_copy(
        update={
            **groups,
            "artifacts": artifacts,
            "invalidated_ids": sorted(set(state.invalidated_ids) | set(plan.invalidated_ids)),
        }
    )


class RetentionService:
    def __init__(self, workspace: Workspace):
        self.workspace = workspace

    def plan(self, selection: CleanupSelection) -> CleanupPlan:
        state = self.workspace.read()
        with self.workspace.mutation(state.version) as transaction:
            return _plan(transaction.state, selection, transaction.root_fd)

    def apply(self, plan: CleanupPlan, expect_version: int, confirm_plan: str) -> CleanupReceipt:
        if confirm_plan != plan.plan_id:
            raise BenchError("CLEANUP_CONFIRMATION_MISMATCH")
        with self.workspace.mutation(expect_version) as transaction:
            state = transaction.state
            current = _plan(state, plan.selection, transaction.root_fd)
            if current != plan or plan.base_version != expect_version:
                raise ConflictError("CLEANUP_PLAN_STALE")
            pending = PendingOperation(
                pending_id=str(uuid4()),
                kind="cleanup",
                base_version=state.version,
                reserved_version=state.version + 1,
                subject_id=str(uuid4()),
                phase="reserved",
                payload={
                    "plan": cast(JSONObject, plan.model_dump(mode="json")),
                },
            )
            invalidated = state.model_copy(
                update={
                    "invalidated_ids": sorted(
                        set(state.invalidated_ids) | set(plan.invalidated_ids)
                    ),
                    "pending": [pending],
                    "cleanup_state": "pending",
                }
            )
            transaction.ensure_capacity(invalidated, 1024)
            transaction.write_model(f"pending/{pending.pending_id}.json", pending)
            transaction.commit(invalidated)
        return self._continue(pending, expect_version + 1)

    def _continue(self, pending: PendingOperation, expect_version: int) -> CleanupReceipt:
        plan = CleanupPlan.model_validate(pending.payload["plan"])
        if pending.phase == "sealed":
            return self._recover_sealed(pending, expect_version)
        rows: list[CleanupRow] = []
        with self.workspace.mutation(expect_version) as transaction:
            self._validate_prefix(transaction, pending, plan)
            rows.extend(_remove_targets(transaction, plan))
            for target in plan.retain:
                rows.append(
                    _row(target.relative_path, "retained_verified", "Exact immutable identity.")
                )
            receipt = CleanupReceipt(
                receipt_id=pending.subject_id,
                plan_id=plan.plan_id,
                workspace_id=plan.workspace_id,
                observed_at=_now(),
                rows=rows,
                pending=any(row.status in ("failed", "not_attempted") for row in rows),
                limitations=LIMITATIONS,
            )
            self._seal(transaction, pending, plan, receipt)
        self._publish_receipt(receipt, expect_version + 1)
        return receipt

    def _recover_sealed(self, pending: PendingOperation, expect_version: int) -> CleanupReceipt:
        relative = str(pending.payload["receipt_relative_path"])
        reset = None
        data = b""
        with self.workspace.mutation(expect_version) as transaction:
            try:
                data, _ = read_owned(transaction.root_fd, relative, STATE_LIMIT)
            except FileNotFoundError:
                # No durable receipt exists: observe again under a new receipt identity.
                reset = _reset_pending(pending)
                transaction.commit(transaction.state.model_copy(update={"pending": [reset]}))
        if reset is not None:
            return self._continue(reset, expect_version + 1)
        receipt = validate_model(data, CleanupReceipt, STATE_LIMIT)
        self._publish_receipt(receipt, expect_version)
        return receipt

    @staticmethod
    def _validate_prefix(
        transaction: WorkspaceTransaction, pending: PendingOperation, plan: CleanupPlan
    ) -> None:
        state = transaction.state
        if state.pending != [pending] or state.workspace_id != plan.workspace_id:
            raise BenchError("CLEANUP_PENDING_NOT_CURRENT")
        root = os.fstat(transaction.root_fd)
        if (root.st_dev, root.st_ino) != (plan.root_device, plan.root_inode):
            raise BenchError("CLEANUP_ROOT_DRIFT")
        for target in plan.retain:
            _, actual = read_owned(transaction.root_fd, target.relative_path, 64 * 1024 * 1024)
            if actual != target.identity:
                raise BenchError("CLEANUP_RETAINED_DRIFT")
        present_seen = False
        for target in plan.remove:
            try:
                _, actual = read_owned(transaction.root_fd, target.relative_path, 64 * 1024 * 1024)
                if actual != target.identity:
                    raise BenchError("CLEANUP_TARGET_DRIFT")
                present_seen = True
            except FileNotFoundError:
                if present_seen:
                    raise BenchError("CLEANUP_RECOVERY_PREFIX_INVALID") from None

    @staticmethod
    def _seal(
        transaction: WorkspaceTransaction,
        pending: PendingOperation,
        plan: CleanupPlan,
        receipt: CleanupReceipt,
    ) -> None:
        relative = f"receipts/{receipt.receipt_id}.json"
        data = canonical_bytes(receipt)
        intents = [
            {"relative_path": relative, "byte_length": len(data), "sha256": bytes_sha256(data)}
        ]
        # Receipt publication is part of the exact cleanup pending prefix.
        updated = pending.model_copy(
            update={
                "phase": "sealed",
                "payload": {
                    **pending.payload,
                    "file_intents": intents,
                    "receipt_relative_path": relative,
                },
            }
        )
        removed = {
            row.relative_path
            for row in receipt.rows
            if row.status in ("removed", "already_absent_verified")
        }
        marked = _mark_artifacts(transaction.state, plan, removed)
        ownership = dict(transaction.state.owned_files)
        for path in removed:
            ownership.pop(path, None)
        transaction.commit(
            marked.model_copy(
                update={"owned_files": ownership, "pending": [updated], "cleanup_state": "partial"}
            )
        )

    def recover(self, expect_version: int) -> WorkspaceState:
        state = self.workspace.read()
        if len(state.pending) != 1 or state.pending[0].kind != "cleanup":
            raise BenchError("CLEANUP_RECOVERY_PENDING_NOT_UNIQUE")
        self._continue(state.pending[0], expect_version)
        return self.workspace.read()

    def _publish_receipt(self, receipt: CleanupReceipt, expect_version: int) -> None:
        relative = f"receipts/{receipt.receipt_id}.json"
        with self.workspace.mutation(expect_version) as transaction:
            pending = transaction.state.pending[0]
            if pending.kind != "cleanup" or pending.subject_id != receipt.receipt_id:
                raise BenchError("CLEANUP_RECEIPT_PENDING_MISMATCH")
            metadata: JSONObject = {
                "receipt_id": receipt.receipt_id,
                "plan_id": receipt.plan_id,
                "relative_path": relative,
                "plan_relative_path": f"pending/{pending.pending_id}.json",
            }
            remaining = _next_pending(pending, receipt)
            current = transaction.state
            if (
                not receipt.pending
                and CleanupPlan.model_validate(pending.payload["plan"]).selection.whole_workspace
            ):
                current = _tombstone(current)
            next_state = current.model_copy(
                update={
                    "pending": remaining,
                    "receipts": [*transaction.state.receipts, metadata],
                    "cleanup_state": "partial" if receipt.pending else "verified",
                }
            )
            transaction.ensure_capacity(next_state, 512)
            try:
                transaction.adopt_pending_file(relative)
            except FileNotFoundError:
                transaction.write_model(relative, receipt)
            transaction.commit(next_state)

    def verify(self, receipt_id: str) -> CleanupVerification:
        state = self.workspace.read()
        records = [r for r in state.receipts if r.get("receipt_id") == receipt_id]
        if len(records) != 1:
            raise BenchError("CLEANUP_RECEIPT_UNKNOWN", receipt_id)
        record = records[0]
        receipt = self.workspace.read_model(
            str(record["relative_path"]), CleanupReceipt, STATE_LIMIT
        )
        journal = self.workspace.read_model(
            str(record["plan_relative_path"]), PendingOperation, STATE_LIMIT
        )
        if journal.kind != "cleanup":
            raise BenchError("CLEANUP_PLAN_CONTROL_INVALID")
        plan = CleanupPlan.model_validate(journal.payload["plan"])
        if plan.plan_id != receipt.plan_id:
            raise BenchError("CLEANUP_PLAN_CONTROL_INVALID")
        rows = self._verification_rows(plan)
        return CleanupVerification(
            receipt_id=receipt_id,
            plan_id=plan.plan_id,
            workspace_id=state.workspace_id,
            observed_at=_now(),
            rows=rows,
            verified=all(
                r.status in ("already_absent_verified", "retained_verified") for r in rows
            ),
            limitations=receipt.limitations,
        )

    def _verification_rows(self, plan: CleanupPlan) -> list[CleanupRow]:
        rows: list[CleanupRow] = []
        with self.workspace.mutation(self.workspace.read().version) as transaction:
            for target in plan.remove:
                try:
                    read_owned(transaction.root_fd, target.relative_path, 64 * 1024 * 1024)
                    rows.append(
                        _row(target.relative_path, "drift_refused", "Removed copy reappeared.")
                    )
                except FileNotFoundError:
                    rows.append(
                        _row(target.relative_path, "already_absent_verified", "Named copy absent.")
                    )
            for target in plan.retain:
                _, actual = read_owned(transaction.root_fd, target.relative_path, 64 * 1024 * 1024)
                status = "retained_verified" if actual == target.identity else "drift_refused"
                rows.append(_row(target.relative_path, status, "Retained identity compared."))
        return rows
