"""Opaque official saved-auth loader reference, with metadata-only target handling."""

import os
import stat
from dataclasses import dataclass
from pathlib import Path

from bench.exceptions import BenchError
from bench.types import JSONObject


@dataclass(frozen=True, slots=True)
class AuthMetadata:
    device: int
    inode: int
    size: int
    mtime_ns: int
    uid: int
    mode: int


def auth_metadata(path: Path) -> AuthMetadata:
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != 0o600
    ):
        raise BenchError("AUTH_METADATA_REFUSED")
    return AuthMetadata(
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_uid,
        stat.S_IMODE(info.st_mode),
    )


class AuthReference:
    def __init__(self, private: Path, target: Path) -> None:
        if not target.is_absolute():
            raise BenchError("AUTH_TARGET_NOT_ABSOLUTE")
        self.before = auth_metadata(target)
        private.mkdir(mode=0o700)
        self.private, self.target = private, target
        self.directory_identity = (private.stat().st_dev, private.stat().st_ino)
        self.reference = private / "auth.json"
        self.reference.symlink_to(target)
        info = self.reference.lstat()
        self.reference_identity = (info.st_dev, info.st_ino)
        _sync_directory(private)
        _sync_directory(private.parent)

    def close(self) -> JSONObject:
        root = self.private.lstat()
        info = self.reference.lstat()
        if (
            not stat.S_ISDIR(root.st_mode)
            or root.st_uid != os.getuid()
            or stat.S_IMODE(root.st_mode) != 0o700
            or (root.st_dev, root.st_ino) != self.directory_identity
            or not stat.S_ISLNK(info.st_mode)
            or (info.st_dev, info.st_ino) != self.reference_identity
            or str(self.reference.readlink()) != str(self.target)
        ):
            raise BenchError("AUTH_REFERENCE_OWNERSHIP_UNKNOWN")
        after = auth_metadata(self.target)
        self.reference.unlink()
        _sync_directory(self.private)
        try:
            self.reference.lstat()
        except FileNotFoundError:
            absent = True
        else:
            raise BenchError("AUTH_REFERENCE_ABSENCE_UNKNOWN")
        # Child client-created files remain private retained subjects until an explicit
        # exact inventory cleanup. The original saved target is never such a subject.
        return {
            "auth_reference_absent": absent,
            "normal_client_auth_metadata_changed": self.before != after,
            "original_target_cleanup": "never_selected",
        }


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
