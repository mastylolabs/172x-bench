"""Internal exact scoped qualification. This is neither a public override nor admission."""

import math
import os
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from bench.adapters.registry import implementation_hash
from bench.exceptions import BenchError
from bench.jsonio import canonical_bytes
from bench.protocols import AttemptContext


@dataclass(frozen=True, slots=True)
class QualificationContract:
    scope_id: str
    implementation_sha256: str
    workspace_id: str
    attempt_id: str
    case_manifest_sha256: str
    rendered_context_sha256: str
    expires_at_epoch: float
    authority_artifact_sha256: str
    maximum_turns: int = 1
    schema_version: int = 1

    def reserve(self, context: AttemptContext) -> None:
        """A root-issued exact one-attempt receipt is consumed durably before any setup."""
        self._strict()
        if not self._matches(context):
            raise BenchError("QUALIFICATION_SCOPE_MISMATCH")
        for identity in (
            self.scope_id,
            self.authority_artifact_sha256,
            self.implementation_sha256,
            self.case_manifest_sha256,
            self.rendered_context_sha256,
        ):
            if (
                not isinstance(identity, str)
                or len(identity) != 64
                or any(char not in "0123456789abcdef" for char in identity)
            ):
                raise BenchError("QUALIFICATION_IDENTITY_INVALID")
        root = Path(tempfile.gettempdir()) / ("172x-bench-qualification-" + self.scope_id)
        try:
            root.mkdir(mode=0o700)
        except FileExistsError as exc:
            raise BenchError("QUALIFICATION_ALREADY_CONSUMED") from exc
        path = root / "consumed.json"
        payload = {
            "scope_id": self.scope_id,
            "attempt_id": self.attempt_id,
            "implementation_sha256": self.implementation_sha256,
            "authority_artifact_sha256": self.authority_artifact_sha256,
            "maximum_turns": 1,
            "reserved": True,
        }
        _new_durable(path, canonical_bytes(payload))

    def _strict(self) -> None:
        if type(self.maximum_turns) is not int or self.maximum_turns != 1:
            raise BenchError("QUALIFICATION_TURN_BOUND_INVALID")
        if type(self.schema_version) is not int or self.schema_version != 1:
            raise BenchError("QUALIFICATION_SCHEMA_INVALID")
        expiry = self.expires_at_epoch
        if type(expiry) is not float or not math.isfinite(expiry):
            raise BenchError("QUALIFICATION_EXPIRY_INVALID")
        if not time.time() <= expiry <= time.time() + 3600:
            raise BenchError("QUALIFICATION_EXPIRY_INVALID")

    def _matches(self, context: AttemptContext) -> bool:
        facts = (
            self.maximum_turns == 1,
            self.implementation_sha256 == implementation_hash(),
            self.workspace_id == context.workspace_id,
            self.attempt_id == context.attempt.attempt_id,
            self.case_manifest_sha256 == context.case.manifest_sha256,
            self.rendered_context_sha256 == context.case.context.rendered_sha256,
            time.time() <= self.expires_at_epoch,
        )
        return all(facts)


def _new_durable(path: Path, data: bytes) -> None:
    parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(
            path.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent
        )
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.fsync(parent)
    except FileExistsError as exc:
        raise BenchError("QUALIFICATION_ALREADY_CONSUMED") from exc
    finally:
        os.close(parent)
