"""Descriptor-relative POSIX ownership and inventory guards."""

import os
import stat
from pathlib import Path

from bench.exceptions import BenchError, StorageError
from bench.jsonio import bytes_sha256
from bench.models import DirectoryIdentity, FileIdentity
from bench.types import relative_path, unique_paths


def private_directory(info: os.stat_result) -> None:
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise BenchError("DIRECTORY_OWNERSHIP_INVALID")
    if stat.S_IMODE(info.st_mode) != 0o700:
        raise BenchError("DIRECTORY_MODE_INVALID")


def private_regular(info: os.stat_result) -> None:
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
        raise BenchError("FILE_OWNERSHIP_INVALID")
    if stat.S_IMODE(info.st_mode) != 0o600:
        raise BenchError("FILE_MODE_INVALID")


def open_directory(path: Path) -> int:
    current = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for component in path.absolute().parts[1:]:
            descriptor = os.open(
                component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=current
            )
            os.close(current)
            current = descriptor
        private_directory(os.fstat(current))
        return current
    except OSError as exc:
        os.close(current)
        raise StorageError("WORKSPACE_OPEN_REFUSED") from exc
    except BenchError:
        os.close(current)
        raise


def parent_descriptor(root_fd: int, relative: str, *, create: bool = False) -> tuple[int, str]:
    parts = relative_path(relative).split("/")
    current = os.dup(root_fd)
    try:
        for part in parts[:-1]:
            if create:
                _mkdir_owned(current, part)
            next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=current)
            private_directory(os.fstat(next_fd))
            os.close(current)
            current = next_fd
        return current, parts[-1]
    except (OSError, BenchError):
        os.close(current)
        raise


def _mkdir_owned(parent_fd: int, name: str) -> None:
    try:
        os.mkdir(name, mode=0o700, dir_fd=parent_fd)
        os.fsync(parent_fd)
    except FileExistsError:
        info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        private_directory(info)


def read_owned(root_fd: int, relative: str, limit: int) -> tuple[bytes, FileIdentity]:
    parent, name = parent_descriptor(root_fd, relative)
    descriptor = -1
    try:
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        before = os.fstat(descriptor)
        private_regular(before)
        if before.st_size > limit:
            raise BenchError("OWNED_FILE_TOO_LARGE")
        chunks: list[bytes] = []
        remaining = limit + 1
        while remaining:
            chunk = os.read(descriptor, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
        after = os.fstat(descriptor)
        if len(data) > limit or (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
            after.st_size,
            after.st_mtime_ns,
            after.st_ctime_ns,
        ):
            raise BenchError("OWNED_FILE_DRIFT")
        identity = FileIdentity(
            device=after.st_dev,
            inode=after.st_ino,
            byte_length=len(data),
            sha256=bytes_sha256(data),
        )
        return data, identity
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        os.close(parent)


def write_new(root_fd: int, relative: str, data: bytes) -> FileIdentity:
    parent, name = parent_descriptor(root_fd, relative, create=True)
    descriptor = -1
    try:
        descriptor = os.open(
            name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent
        )
        view = memoryview(data)
        while view:
            count = os.write(descriptor, view)
            if count <= 0:
                raise StorageError("IMMUTABLE_WRITE_SHORT")
            view = view[count:]
        os.fsync(descriptor)
        info = os.fstat(descriptor)
        private_regular(info)
        os.fsync(parent)
        return FileIdentity(
            device=info.st_dev, inode=info.st_ino, byte_length=len(data), sha256=bytes_sha256(data)
        )
    except FileExistsError as exc:
        raise BenchError("IMMUTABLE_COLLISION") from exc
    except OSError as exc:
        raise StorageError("IMMUTABLE_WRITE_FAILED") from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        os.close(parent)


def inventory(root_fd: int, prefix: str = "") -> list[str]:
    names = sorted(os.listdir(root_fd))
    unique_paths(names)
    result: list[str] = []
    for name in names:
        relative = f"{prefix}/{name}" if prefix else name
        relative_path(relative)
        info = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
        if stat.S_ISDIR(info.st_mode):
            result.extend(_directory_inventory(root_fd, name, relative))
        else:
            private_regular(info)
            result.append(relative)
    return result


def _directory_inventory(root_fd: int, name: str, relative: str) -> list[str]:
    child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd)
    try:
        private_directory(os.fstat(child))
        return inventory(child, relative)
    finally:
        os.close(child)


def directory_inventory(root_fd: int, prefix: str = "") -> dict[str, DirectoryIdentity]:
    result: dict[str, DirectoryIdentity] = {}
    for name in sorted(os.listdir(root_fd)):
        info = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
        if not stat.S_ISDIR(info.st_mode):
            continue
        relative = f"{prefix}/{name}" if prefix else name
        relative_path(relative)
        child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd)
        try:
            result[relative] = _directory_identity(os.fstat(child))
            result.update(directory_inventory(child, relative))
        finally:
            os.close(child)
    return result


def owned_parents(root_fd: int, relative: str) -> dict[str, DirectoryIdentity]:
    result: dict[str, DirectoryIdentity] = {}
    current = os.dup(root_fd)
    parts = relative_path(relative).split("/")[:-1]
    try:
        for index, name in enumerate(parts):
            child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=current)
            os.close(current)
            current = child
            result["/".join(parts[: index + 1])] = _directory_identity(os.fstat(current))
        return result
    finally:
        os.close(current)


def _directory_identity(info: os.stat_result) -> DirectoryIdentity:
    private_directory(info)
    return DirectoryIdentity(device=info.st_dev, inode=info.st_ino, uid=info.st_uid)
