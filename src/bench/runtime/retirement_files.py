"""Exact postorder retirement manifests and nofollow forward-only continuation."""

import hashlib
import os
import stat
import tempfile
from pathlib import Path
from typing import Literal

from pydantic import Field, model_validator

from bench.exceptions import BenchError
from bench.jsonio import canonical_bytes
from bench.models import StrictModel
from bench.protocols import AttemptContext
from bench.runtime.capture_pack import RAW_BYTE_LIMIT
from bench.types import JSONObject, relative_path

MANIFEST_BYTE_LIMIT = 1048576
# Compact rows: path, device, inode, mode, file mtime, file length, file SHA256.
type Entry = tuple[str, int, int, Literal[384, 448], int, int, str]


class RetirementRoot(StrictModel):
    path: str = Field(max_length=4096)
    owner: JSONObject
    entries: list[Entry] = Field(min_length=1, max_length=8192)

    @model_validator(mode="before")
    @classmethod
    def array_rows(cls, value: object) -> object:
        if isinstance(value, dict) and isinstance(value.get("entries"), list):
            return {
                **value,
                "entries": [
                    tuple(row) if isinstance(row, list) else row for row in value["entries"]
                ],
            }
        return value

    @model_validator(mode="after")
    def finite_entries(self) -> "RetirementRoot":
        names = [row[0] for row in self.entries]
        if names[-1] != "." or len(set(names)) != len(names):
            raise ValueError("RETIREMENT_ENTRY_INVENTORY_INVALID")
        for row in self.entries:
            _validate_entry(row)
        return self


def _validate_entry(row: Entry) -> None:
    name, _, _, mode, modified, length, sha = row
    if name != ".":
        relative_path(name)
    if mode == 448:
        if (modified, length, sha) != (0, 0, ""):
            raise ValueError("RETIREMENT_DIRECTORY_INVALID")
    elif length < 0 or length > RAW_BYTE_LIMIT or len(sha) != 64:
        raise ValueError("RETIREMENT_FILE_INVALID")


def manifest_root(path: Path, owner: JSONObject) -> RetirementRoot:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        entries = _inventory(fd, ".")
    finally:
        os.close(fd)
    result = RetirementRoot(path=str(path), owner=owner, entries=entries)
    if len(canonical_bytes(result)) > MANIFEST_BYTE_LIMIT:
        raise BenchError("POST_SEAL_MANIFEST_BOUND")
    return result


def retire_manifest(context: AttemptContext, root: RetirementRoot) -> None:
    path = Path(root.path)
    _intent_owner(context, path, root)
    parent_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fd = os.open(path.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
        except FileNotFoundError:
            return  # Only this exact durably reserved root may already be absent.
        try:
            present = _remaining(fd, root)
            for row in root.entries[:-1]:
                if row[0] in present:
                    _root_binding(parent_fd, path.name, root.entries[-1])
                    _remove_entry(fd, row, root)
            _root_binding(parent_fd, path.name, root.entries[-1])
            os.rmdir(path.name, dir_fd=parent_fd)
            os.fsync(parent_fd)
        finally:
            os.close(fd)
    finally:
        os.close(parent_fd)


def _intent_owner(context: AttemptContext, path: Path, root: RetirementRoot) -> None:
    prefix = "172x-bench-" + context.workspace_id + "-" + context.attempt.attempt_id + "-"
    owner = root.owner
    if (
        path.parent != Path(tempfile.gettempdir())
        or not path.name.startswith(prefix)
        or owner.get("workspace_id") != context.workspace_id
        or owner.get("attempt_id") != context.attempt.attempt_id
        or (owner.get("device"), owner.get("inode")) != root.entries[-1][1:3]
    ):
        raise BenchError("POST_SEAL_ROOT_IDENTITY_MISMATCH")


def _inventory(fd: int, relative: str) -> list[Entry]:
    directory = _directory_entry(fd, relative)
    result: list[Entry] = []
    names = sorted(
        os.listdir(fd), key=lambda name: (name in {"inventory.json", "owner.json"}, name)
    )
    for name in names:
        child = name if relative == "." else relative + "/" + name
        relative_path(child)
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if stat.S_ISDIR(info.st_mode):
            nested = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            try:
                result.extend(_inventory(nested, child))
            finally:
                os.close(nested)
        else:
            result.append(_file_entry(fd, name, child))
        if len(result) >= 8192:
            raise BenchError("POST_SEAL_MANIFEST_BOUND")
    result.append(directory)
    return result


def _directory_entry(fd: int, relative: str) -> Entry:
    info = os.fstat(fd)
    if not (
        stat.S_ISDIR(info.st_mode)
        and info.st_uid == os.getuid()
        and stat.S_IMODE(info.st_mode) == 0o700
    ):
        raise BenchError("POST_SEAL_DIRECTORY_NOT_OWNED")
    return relative, info.st_dev, info.st_ino, 448, 0, 0, ""


def _file_entry(fd: int, name: str, relative: str) -> Entry:
    file_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    try:
        info = os.fstat(file_fd)
        if not (
            stat.S_ISREG(info.st_mode)
            and info.st_uid == os.getuid()
            and info.st_nlink == 1
            and stat.S_IMODE(info.st_mode) == 0o600
            and info.st_size <= RAW_BYTE_LIMIT
        ):
            raise BenchError("POST_SEAL_FILE_NOT_OWNED")
        sha, length = hashlib.sha256(), 0
        while body := os.read(file_fd, 1048576):
            sha.update(body)
            length += len(body)
            if length > info.st_size:
                raise BenchError("POST_SEAL_FILE_DRIFT")
        after = os.fstat(file_fd)
        if length != info.st_size or (info.st_dev, info.st_ino, info.st_mtime_ns) != (
            after.st_dev,
            after.st_ino,
            after.st_mtime_ns,
        ):
            raise BenchError("POST_SEAL_FILE_DRIFT")
        return relative, info.st_dev, info.st_ino, 384, info.st_mtime_ns, length, sha.hexdigest()
    finally:
        os.close(file_fd)


def _remaining(fd: int, root: RetirementRoot) -> set[str]:
    observed = {row[0]: row for row in _inventory(fd, ".")}
    expected = {row[0]: row for row in root.entries}
    if observed.keys() - expected.keys():
        raise BenchError("POST_SEAL_FOREIGN_ENTRY")
    present_seen = False
    for row in root.entries:
        actual = observed.get(row[0])
        if actual is None:
            if present_seen:
                raise BenchError("POST_SEAL_INVALID_DELETION_PREFIX")
        elif actual != row:
            raise BenchError("POST_SEAL_ENTRY_DRIFT")
        else:
            present_seen = True
    return set(observed)


def _root_binding(fd: int, name: str, row: Entry) -> None:
    info = os.stat(name, dir_fd=fd, follow_symlinks=False)
    if (info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode), info.st_uid) != (
        row[1],
        row[2],
        row[3],
        os.getuid(),
    ) or not stat.S_ISDIR(info.st_mode):
        raise BenchError("POST_SEAL_ROOT_DRIFT")


def _remove_entry(root_fd: int, row: Entry, root: RetirementRoot) -> None:
    parts = row[0].split("/")
    parent = os.dup(root_fd)
    expected = {entry[0]: entry for entry in root.entries}
    try:
        for index, part in enumerate(parts[:-1]):
            nested = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            os.close(parent)
            parent = nested
            name = "/".join(parts[: index + 1])
            if _directory_entry(parent, name) != expected[name]:
                raise BenchError("POST_SEAL_DIRECTORY_DRIFT")
        name = parts[-1]
        if row[3] == 384:
            if _file_entry(parent, name, row[0]) != row:
                raise BenchError("POST_SEAL_ENTRY_DRIFT")
            _file_binding(parent, name, row)
            os.unlink(name, dir_fd=parent)
        else:
            _root_binding(parent, name, row)
            os.rmdir(name, dir_fd=parent)
        os.fsync(parent)
    finally:
        os.close(parent)


def _file_binding(fd: int, name: str, row: Entry) -> None:
    info = os.stat(name, dir_fd=fd, follow_symlinks=False)
    actual = (info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode), info.st_mtime_ns, info.st_size)
    if actual != row[1:6] or not (
        stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1
    ):
        raise BenchError("POST_SEAL_ENTRY_DRIFT")
