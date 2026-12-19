"""Read only a bounded executable candidate, never a credential-shaped file."""

import hashlib
import os
import stat
from pathlib import Path

from bench.exceptions import BenchError


def binary_digest(path: Path) -> str:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        valid = (
            stat.S_ISREG(info.st_mode),
            info.st_nlink == 1,
            bool(info.st_mode & 0o111),
            1048576 <= info.st_size <= 1073741824,
        )
        if not all(valid):
            raise BenchError("BINARY_METADATA_REFUSED")
        identity = hashlib.sha256()
        with os.fdopen(fd, "rb", closefd=False) as stream:
            while data := stream.read(1048576):
                identity.update(data)
        after = os.fstat(fd)
        if (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns) != (
            after.st_dev,
            after.st_ino,
            after.st_size,
            after.st_mtime_ns,
        ):
            raise BenchError("BINARY_IDENTITY_CHANGED")
        return identity.hexdigest()
    finally:
        os.close(fd)
