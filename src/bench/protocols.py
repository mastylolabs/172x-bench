"""Injected execution boundary; core never opens a model/client/container itself."""

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

from bench.models import (
    AdapterProfile,
    ArtifactPayload,
    Attempt,
    AttemptResult,
    FrozenPlan,
    ValidatedCase,
)
from bench.types import JSONObject


@dataclass(frozen=True, slots=True)
class AttemptContext:
    workspace_path: Path
    workspace_id: str
    attempt: Attempt
    plan: FrozenPlan
    case: ValidatedCase
    instruction_text: str
    reference_inputs: tuple[tuple[str, bytes], ...]
    absolute_deadline: float


@dataclass(frozen=True, slots=True)
class ExecutionResult:
    result: AttemptResult
    artifacts: tuple[ArtifactPayload, ...] = ()


@dataclass(frozen=True, slots=True)
class PreparedRetirement:
    intent: JSONObject
    receipt: ArtifactPayload


class AttemptExecutor(Protocol):
    @property
    def profile(self) -> AdapterProfile: ...

    def execute(self, context: AttemptContext) -> ExecutionResult: ...

    def cancel(self, context: AttemptContext) -> ExecutionResult: ...

    def recover(self, context: AttemptContext) -> ExecutionResult: ...


@runtime_checkable
class PostSealExecutor(Protocol):
    """Legacy receipt-only test seam; callbacks must have no destructive external effects."""

    def acknowledge_sealed(
        self, context: AttemptContext, execution: ExecutionResult
    ) -> tuple[ArtifactPayload, ...]: ...


@runtime_checkable
class PreparedPostSealExecutor(Protocol):
    """Supported actual retirement: read-only preparation, then journaled exact effects."""

    def prepare_sealed(
        self, context: AttemptContext, execution: ExecutionResult
    ) -> PreparedRetirement | None: ...

    def acknowledge_prepared(self, context: AttemptContext, intent: JSONObject) -> None: ...
