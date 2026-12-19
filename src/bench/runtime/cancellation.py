"""Durable cross-process intent; the live owner remains responsible for stop and reap."""

import os
from pathlib import Path

from bench.exceptions import BenchError
from bench.jsonio import canonical_bytes
from bench.protocols import AttemptContext
from bench.runtime.ownership import discover_roots, read_owned


def request_cancel(context: AttemptContext) -> list[Path]:
    roots = discover_roots(context)
    value = {"schema_version": 1, "attempt_id": context.attempt.attempt_id, "requested": True}
    for root in roots:
        path = root / "cancel.json"
        parent = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            try:
                fd = os.open(
                    path.name,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600,
                    dir_fd=parent,
                )
            except FileExistsError:
                if read_owned(path) != value:
                    raise BenchError("CANCEL_INTENT_CONFLICT") from None
            else:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(canonical_bytes(value))
                    stream.flush()
                    os.fsync(stream.fileno())
                os.fsync(parent)
        finally:
            os.close(parent)
    return roots


def cancellation_requested(root: Path, attempt_id: str) -> bool:
    path = root / "cancel.json"
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    value = read_owned(path)
    if value != {"schema_version": 1, "attempt_id": attempt_id, "requested": True}:
        raise BenchError("CANCEL_INTENT_INVALID")
    return True
