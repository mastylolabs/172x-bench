"""First-party stdlib-only descriptor observer and CAS writer for /work.

This source is delivered to a separate bounded helper. Target files are always data.
"""

import base64
import hashlib
import json
import os
import platform
import stat
import sys
import unicodedata
from contextlib import suppress
from typing import cast
from uuid import uuid4

type Value = bool | int | float | str | list[Value] | dict[str, Value] | None


def check_path(path: str) -> list[str]:
    parts = path.split("/")
    if len(path.encode("utf-8")) > 1024 or len(parts) > 64:
        raise ValueError("PATH_BOUND")
    for part in parts:
        if part in {"", ".", "..", ".git"} or ":" in part or "\\" in part:
            raise ValueError("PATH_INVALID")
        if any(ord(char) < 32 or ord(char) == 127 for char in part):
            raise ValueError("PATH_INVALID")
    return parts


def _identity(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_nlink


def _read(fd: int, name: str, before: os.stat_result) -> bytes:
    child = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    try:
        current = os.fstat(child)
        if not stat.S_ISREG(current.st_mode) or current.st_nlink != 1:
            raise ValueError("UNSUPPORTED_ENTRY")
        if current.st_size > 1048576 or _identity(current) != _identity(before):
            raise ValueError("ENTRY_BOUND_OR_CHANGED")
        result = bytearray()
        while piece := os.read(child, min(65536, 1048577 - len(result))):
            result.extend(piece)
            if len(result) > 1048576:
                raise ValueError("FILE_BOUND")
        if len(result) != current.st_size or _identity(os.fstat(child)) != _identity(current):
            raise ValueError("ENTRY_CHANGED")
        return bytes(result)
    finally:
        os.close(child)


def _walk(fd: int, prefix: str, rows: list[dict[str, Value]], keys: set[str]) -> None:
    before = os.fstat(fd)
    for name in sorted(os.listdir(fd)):
        path = prefix + name
        check_path(path)
        key = unicodedata.normalize("NFC", path).casefold()
        if key in keys:
            raise ValueError("PATH_COLLISION")
        if len(keys) >= 8192:
            raise ValueError("TREE_ENTRY_BOUND")
        keys.add(key)
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if stat.S_ISDIR(info.st_mode):
            child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            try:
                if _identity(os.fstat(child)) != _identity(info):
                    raise ValueError("ENTRY_CHANGED")
                _walk(child, path + "/", rows, keys)
            finally:
                os.close(child)
        else:
            _file_row(fd, name, path, info, rows)
    after = os.fstat(fd)
    if _identity(before) != _identity(after):
        raise ValueError("DIRECTORY_CHANGED")


def _file_row(
    fd: int, name: str, path: str, info: os.stat_result, rows: list[dict[str, Value]]
) -> None:
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("UNSUPPORTED_ENTRY")
    if len(rows) >= 128:
        raise ValueError("FILE_COUNT_BOUND")
    data = _read(fd, name, info)
    total = sum(cast(int, row["size"]) for row in rows) + len(data)
    if total > 16777216:
        raise ValueError("TREE_BOUND")
    rows.append(
        {
            "path": path,
            "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "data_base64": base64.b64encode(data).decode("ascii"),
        }
    )


def inventory(root: str = "/work") -> dict[str, Value]:
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    rows: list[dict[str, Value]] = []
    try:
        _walk(fd, "", rows, set())
    finally:
        os.close(fd)
    rows.sort(key=lambda row: cast(str, row["path"]))
    return {
        "files": cast(list[Value], rows),
        "total_bytes": sum(cast(int, row["size"]) for row in rows),
        "python": platform.python_version(),
        "unicode": unicodedata.unidata_version,
    }


def _parent(root: str, parts: list[str], *, seed: bool) -> int:
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            if seed:
                with suppress(FileExistsError):
                    os.mkdir(part, mode=0o700, dir_fd=fd)
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except OSError:
        os.close(fd)
        raise


def _old(fd: int, leaf: str, expected: str | None) -> bytes:
    try:
        info = os.stat(leaf, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        if expected is not None:
            raise ValueError("CAS_MISSING") from None
        return b""
    old = _read(fd, leaf, info)
    if expected is None or hashlib.sha256(old).hexdigest() != expected:
        raise ValueError("CAS_MISMATCH")
    return old


def write_file(
    path: str, content: str, expected: str | None, root: str = "/work", *, seed: bool = False
) -> dict[str, Value]:
    parts = check_path(path)
    data = content.encode("utf-8")
    if len(data) > 1048576:
        raise ValueError("FILE_BOUND")
    current = inventory(root)
    rows = cast(list[dict[str, Value]], current["files"])
    _capacity(rows, path, len(data))
    fd = _parent(root, parts, seed=seed)
    try:
        _old(fd, parts[-1], expected)
        _replace(fd, parts[-1], data)
        info = os.stat(parts[-1], dir_fd=fd, follow_symlinks=False)
        if _read(fd, parts[-1], info) != data:
            raise ValueError("WRITE_VERIFY_FAILED")
    finally:
        os.close(fd)
    return {
        "path": path,
        "sha256": hashlib.sha256(data).hexdigest(),
        "size": len(data),
        "write_verified": True,
    }


def _capacity(rows: list[dict[str, Value]], path: str, size: int) -> None:
    old_size = sum(cast(int, row["size"]) for row in rows if row["path"] == path)
    exists = any(row["path"] == path for row in rows)
    if not exists and len(rows) >= 128:
        raise ValueError("FILE_COUNT_BOUND")
    total = sum(cast(int, row["size"]) for row in rows) - old_size + size
    if total > 16777216:
        raise ValueError("TREE_BOUND")
    _collision(rows, path)


def _collision(rows: list[dict[str, Value]], path: str) -> None:
    key = unicodedata.normalize("NFC", path).casefold()
    keys = {
        unicodedata.normalize("NFC", cast(str, row["path"])).casefold()
        for row in rows
        if row["path"] != path
    }
    if key in keys:
        raise ValueError("PATH_COLLISION")


def _replace(fd: int, leaf: str, data: bytes) -> None:
    temp = ".bench-cas-" + str(uuid4())
    output = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
    try:
        with os.fdopen(output, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.rename(temp, leaf, src_dir_fd=fd, dst_dir_fd=fd)
        os.fsync(fd)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temp, dir_fd=fd)


def main() -> None:
    raw = sys.stdin.buffer.read(1048577)
    if len(raw) > 1048576:
        raise ValueError("INPUT_BOUND")
    job = json.loads(raw)
    if job == {"operation": "snapshot"}:
        result = inventory()
    elif set(job) == {"operation", "path", "content", "expected_sha256"}:
        if job["operation"] not in {"write", "seed"}:
            raise ValueError("OPERATION_INVALID")
        try:
            result = write_file(
                job["path"], job["content"], job["expected_sha256"], seed=job["operation"] == "seed"
            )
        except ValueError as exc:
            code = str(exc)
            if code not in {"CAS_MISMATCH", "CAS_MISSING"}:
                raise
            sys.stdout.write(json.dumps({"error": code}, separators=(",", ":")))
            raise SystemExit(2) from exc
    else:
        raise ValueError("JOB_INVALID")
    sys.stdout.write(json.dumps(result, ensure_ascii=True, sort_keys=True, separators=(",", ":")))


if __name__ == "__main__":
    main()
