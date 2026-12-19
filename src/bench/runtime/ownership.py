"""Private ephemeral root with exact marker and atomically durable live inventory."""

import os
import stat
import tempfile
from pathlib import Path
from uuid import uuid4

from bench.exceptions import BenchError
from bench.jsonio import canonical_bytes
from bench.protocols import AttemptContext
from bench.runtime.validation import object_json
from bench.types import JSONObject, JSONValue, uuid4_id


class RuntimeRoot:
    def __init__(self, context: AttemptContext, implementation_sha256: str) -> None:
        nonce = str(uuid4())
        prefix = "172x-bench-" + context.workspace_id + "-" + context.attempt.attempt_id + "-"
        self.path = Path(tempfile.mkdtemp(prefix=prefix))
        self.path.chmod(0o700)
        info = self.path.lstat()
        self.marker: JSONObject = {
            "schema_version": 1,
            "workspace_id": context.workspace_id,
            "attempt_id": context.attempt.attempt_id,
            "nonce": nonce,
            "device": info.st_dev,
            "inode": info.st_ino,
            "implementation_sha256": implementation_sha256,
            "profile_id": "codex-dynamic-product-v1",
        }
        self.inventory: JSONObject = {
            "resources": [],
            "host_pid": None,
            "host_closed": False,
            "host_start_requested": False,
            "auth_target": None,
            "sealed": False,
        }
        self._write("owner.json", self.marker, new=True)
        self._write("inventory.json", self.inventory, new=True)

    @classmethod
    def restore(cls, context: AttemptContext, path: Path) -> "RuntimeRoot":
        root = cls.__new__(cls)
        root.path = path
        root.marker = verify_root(path, context)
        root.inventory = read_owned(path / "inventory.json")
        return root

    def _write(self, name: str, value: JSONObject, *, new: bool = False) -> None:
        fd = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        temp = ".inventory-" + str(uuid4())
        try:
            target = name if new else temp
            output = os.open(
                target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd
            )
            with os.fdopen(output, "wb") as stream:
                stream.write(canonical_bytes(value))
                stream.flush()
                os.fsync(stream.fileno())
            if not new:
                prior = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if (
                    not stat.S_ISREG(prior.st_mode)
                    or prior.st_uid != os.getuid()
                    or prior.st_nlink != 1
                ):
                    raise BenchError("RUNTIME_LEDGER_NOT_OWNED")
                os.rename(temp, name, src_dir_fd=fd, dst_dir_fd=fd)
            os.fsync(fd)
        finally:
            os.close(fd)

    def update(self, **values: JSONValue) -> None:
        self.inventory.update(values)
        self._write("inventory.json", self.inventory)

    def resources(self, rows: list[JSONObject]) -> None:
        self.update(resources=list(rows))

    def identity(self) -> JSONObject:
        return {
            "kind": "capture_root",
            "path": str(self.path),
            "owner": self.marker,
            "sealed": self.inventory["sealed"],
        }


def discover_roots(context: AttemptContext) -> list[Path]:
    parent = Path(tempfile.gettempdir())
    prefix = "172x-bench-" + context.workspace_id + "-" + context.attempt.attempt_id + "-"
    paths = sorted(parent.glob(prefix + "*"))
    if len(paths) > 16:
        raise BenchError("RECOVERY_ROOT_COUNT_BOUND")
    for path in paths:
        verify_root(path, context)
    return paths


def verify_root(path: Path, context: AttemptContext) -> JSONObject:
    prefix = "172x-bench-" + context.workspace_id + "-" + context.attempt.attempt_id + "-"
    if path.parent != Path(tempfile.gettempdir()) or not path.name.startswith(prefix):
        raise BenchError("RECOVERY_ROOT_PREFIX_MISMATCH")
    info = path.lstat()
    if not all(
        (
            stat.S_ISDIR(info.st_mode),
            info.st_uid == os.getuid(),
            stat.S_IMODE(info.st_mode) == 0o700,
        )
    ):
        raise BenchError("RECOVERY_ROOT_NOT_OWNED")
    marker = read_owned(path / "owner.json")
    expected = {
        "schema_version",
        "workspace_id",
        "attempt_id",
        "nonce",
        "device",
        "inode",
        "implementation_sha256",
        "profile_id",
    }
    if set(marker) != expected:
        raise BenchError("RECOVERY_OWNER_MISMATCH")
    _marker_identities(marker)
    fields: JSONObject = {
        "schema_version": 1,
        "workspace_id": context.workspace_id,
        "attempt_id": context.attempt.attempt_id,
        "device": info.st_dev,
        "inode": info.st_ino,
        "profile_id": "codex-dynamic-product-v1",
    }
    if any(marker[key] != value for key, value in fields.items()):
        raise BenchError("RECOVERY_OWNER_MISMATCH")
    return marker


def read_owned(path: Path) -> JSONObject:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_size > 1048576
        ):
            raise BenchError("RUNTIME_CONTROL_NOT_OWNED")
        data = os.read(fd, 1048577)
        after = os.fstat(fd)
        if len(data) != info.st_size or (info.st_ino, info.st_mtime_ns) != (
            after.st_ino,
            after.st_mtime_ns,
        ):
            raise BenchError("RUNTIME_CONTROL_CHANGED")
        return object_json(data)
    finally:
        os.close(fd)


def retire_private_tree(path: Path) -> None:
    """No symlink traversal; inventory each owned child and recheck before unlink."""
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise BenchError("PRIVATE_DIRECTORY_NOT_OWNED")
    for child in sorted(path.iterdir()):
        before = child.lstat()
        if before.st_uid != os.getuid():
            raise BenchError("PRIVATE_CHILD_NOT_OWNED")
        if stat.S_ISDIR(before.st_mode):
            retire_private_tree(child)
        elif stat.S_ISREG(before.st_mode) and before.st_nlink == 1:
            after = child.lstat()
            if (before.st_dev, before.st_ino, before.st_mtime_ns) != (
                after.st_dev,
                after.st_ino,
                after.st_mtime_ns,
            ):
                raise BenchError("PRIVATE_CHILD_CHANGED")
            child.unlink()
        else:
            raise BenchError("PRIVATE_CHILD_UNSUPPORTED")
    current = path.lstat()
    if (info.st_dev, info.st_ino) != (current.st_dev, current.st_ino):
        raise BenchError("PRIVATE_DIRECTORY_CHANGED")
    path.rmdir()


def _marker_identities(marker: JSONObject) -> None:
    if not all(type(marker[key]) is int for key in ("schema_version", "device", "inode")):
        raise BenchError("RECOVERY_OWNER_MISMATCH")
    nonce, identity = marker["nonce"], marker["implementation_sha256"]
    if not isinstance(nonce, str) or not isinstance(identity, str):
        raise BenchError("RECOVERY_OWNER_MISMATCH")
    try:
        uuid4_id(nonce)
    except ValueError as exc:
        raise BenchError("RECOVERY_OWNER_MISMATCH") from exc
    if len(identity) != 64 or any(char not in "0123456789abcdef" for char in identity):
        raise BenchError("RECOVERY_OWNER_MISMATCH")
