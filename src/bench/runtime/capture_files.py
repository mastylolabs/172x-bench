"""Finite nofollow reads of private positively owned capture controls."""

import os
import stat
from pathlib import Path

from bench.exceptions import BenchError


def owned_bytes(path: Path, limit: int) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not (
            stat.S_ISREG(info.st_mode)
            and info.st_nlink == 1
            and info.st_uid == os.getuid()
            and stat.S_IMODE(info.st_mode) == 0o600
            and info.st_size <= limit
        ):
            raise BenchError("SEALED_CAPTURE_NOT_OWNED")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            data = stream.read(limit + 1)
        after = os.fstat(fd)
        if len(data) != info.st_size or (info.st_dev, info.st_ino, info.st_mtime_ns) != (
            after.st_dev,
            after.st_ino,
            after.st_mtime_ns,
        ):
            raise BenchError("SEALED_CAPTURE_DRIFT")
        return data
    finally:
        os.close(fd)


def owned_directory(path: Path) -> None:
    info = path.lstat()
    if not (
        stat.S_ISDIR(info.st_mode)
        and info.st_uid == os.getuid()
        and stat.S_IMODE(info.st_mode) == 0o700
    ):
        raise BenchError("SEALED_CAPTURE_NOT_OWNED")
