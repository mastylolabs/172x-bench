"""Finite metadata admission keeps paid attempts recoverable under the state bound."""

import re

from bench.exceptions import BenchError
from bench.jsonio import canonical_bytes
from bench.models import ArtifactPayload, WorkspaceState

STATE_LIMIT = 8 * 1024 * 1024
ATTEMPT_STATE_ALLOWANCE = 128 * 1024
POST_SEAL_RECEIPT_LIMIT = 1
POST_SEAL_INTENT_ALLOWANCE = 1048576 + 32768
_KIND = re.compile(r"[A-Za-z0-9_.:-]{1,64}\Z")


def require_launch_capacity(
    state: WorkspaceState, launch_count: int = 1, additional_bytes: int = 0
) -> None:
    """Reserve finite result, journals, grade and one human summary before effects."""
    if (
        launch_count < 0
        or additional_bytes < 0
        or len(canonical_bytes(state)) + launch_count * ATTEMPT_STATE_ALLOWANCE + additional_bytes
        > STATE_LIMIT
    ):
        raise BenchError(
            "ATTEMPT_STATE_CAPACITY_REFUSED",
            remedy="Preserve all attempts; select an explicit owned cleanup before retrying.",
        )


def require_payload_envelope(payloads: tuple[ArtifactPayload, ...], limit: int) -> None:
    ids = [payload.artifact_id for payload in payloads]
    if len(ids) > limit or len(ids) != len(set(ids)):
        raise BenchError("ATTEMPT_ARTIFACT_COUNT_BOUND")
    if any(_KIND.fullmatch(payload.kind) is None for payload in payloads):
        raise BenchError("ATTEMPT_ARTIFACT_KIND_BOUND")
