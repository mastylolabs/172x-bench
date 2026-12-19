"""Byte-exact durable critical capture outside every task namespace."""

import hashlib
import os
import re
import stat
from pathlib import Path
from uuid import uuid4

from bench.exceptions import BenchError
from bench.jsonio import canonical_bytes
from bench.models import ArtifactPayload, CaptureManifest
from bench.runtime.capture_pack import (
    ARCHIVE_LIMIT,
    DEDICATED_CHANNELS,
    DEDICATED_LIMIT,
    FRAME_COUNT_LIMIT,
    NORMAL_FRAME_LIMIT,
    RAW_BYTE_LIMIT,
    CapturedFrame,
    durable_raw,
    frame_identity,
    pack_frames,
)
from bench.runtime.validation import FRAME_LIMIT
from bench.types import JSONObject


class CaptureJournal:
    def __init__(
        self, root: Path, *, limit: int = RAW_BYTE_LIMIT, frame_cap: int = FRAME_COUNT_LIMIT
    ) -> None:
        root.mkdir(mode=0o700)
        self.root = root
        self.limit = min(limit, RAW_BYTE_LIMIT)
        self.frame_cap = min(frame_cap, FRAME_COUNT_LIMIT)
        self.total = 0
        self.payloads: list[ArtifactPayload] = []
        self.channels: dict[str, str] = {}
        self.reasons: list[str] = []
        self.closed = False
        self.emergency = False
        self.frames: list[CapturedFrame] = []
        self.dedicated_count = 0
        self.packed: tuple[ArtifactPayload, ...] | None = None
        durable_raw(root, "frames.jsonl", b"")

    def retain(
        self,
        channel: str,
        data: bytes,
        *,
        critical: bool = True,
        trust: str = "untrusted_task_data",
        frame: bool = False,
    ) -> str:
        if self.closed:
            raise BenchError("CAPTURE_CLOSED")
        self._admit_channel(channel)
        permitted = self._permitted(channel, data, frame)
        if permitted < len(data):
            self.incomplete(channel, "CAPTURE_OVERFLOW")
            if permitted > 0:
                self._write(channel, data[:permitted], trust, dedicated=False)
            raise BenchError("CAPTURE_OVERFLOW")
        dedicated = channel in DEDICATED_CHANNELS
        if dedicated and self.dedicated_count >= DEDICATED_LIMIT:
            self.incomplete(channel, "CAPTURE_REFERENCED_COUNT_BOUND")
            self._write(channel, data, trust, dedicated=False)
            raise BenchError("CAPTURE_REFERENCED_COUNT_BOUND")
        identity = self._write(channel, data, trust, dedicated=dedicated)
        self.channels.setdefault(channel, "collecting" if critical else "complete")
        return identity

    def _admit_channel(self, channel: str) -> None:
        if re.fullmatch(r"[A-Za-z0-9_.:-]{1,56}", channel) is None:
            raise BenchError("CAPTURE_CHANNEL_INVALID")
        existing = {frame.payload.kind for frame in self.frames}
        if channel not in existing and len(existing) >= ARCHIVE_LIMIT:
            self.incomplete(channel, "CAPTURE_CHANNEL_COUNT_BOUND")
            raise BenchError("CAPTURE_CHANNEL_COUNT_BOUND")

    def _permitted(self, channel: str, data: bytes, frame: bool) -> int:
        count_limit = min(
            self.frame_cap, FRAME_COUNT_LIMIT if self.emergency else NORMAL_FRAME_LIMIT
        )
        if len(self.frames) >= count_limit:
            self.incomplete(channel, "CAPTURE_FRAME_COUNT_BOUND")
            raise BenchError("CAPTURE_FRAME_COUNT_BOUND")
        reserved = 0 if self.emergency or self.limit < RAW_BYTE_LIMIT else 1048576
        return min(self.limit - reserved - self.total, FRAME_LIMIT if frame else len(data))

    def _write(self, channel: str, data: bytes, trust: str, *, dedicated: bool) -> str:
        identity = str(uuid4())
        payload = ArtifactPayload(
            identity,
            channel,
            data,
            "bench_observed",
            "trusted_control_fact" if trust == "trusted_control_fact" else "untrusted_task_data",
        )
        captured = CapturedFrame(payload, dedicated)
        try:
            durable_raw(self.root, identity + ".raw", data)
            root_fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                self._append_index(root_fd, captured)
            finally:
                os.close(root_fd)
        except OSError as exc:
            self.incomplete(channel, "CAPTURE_IO_FAILED")
            raise BenchError("CAPTURE_IO_FAILED") from exc
        self.payloads.append(payload)
        self.frames.append(captured)
        self.dedicated_count += dedicated
        self.total += len(data)
        return identity

    def _append_index(self, root_fd: int, frame: CapturedFrame) -> None:
        fd = os.open("frames.jsonl", os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW, dir_fd=root_fd)
        try:
            info = os.fstat(fd)
            if not (
                stat.S_ISREG(info.st_mode)
                and info.st_nlink == 1
                and info.st_uid == os.getuid()
                and stat.S_IMODE(info.st_mode) == 0o600
            ):
                raise BenchError("CAPTURE_INDEX_NOT_OWNED")
            with os.fdopen(fd, "ab", closefd=False) as stream:
                stream.write(canonical_bytes(frame_identity(frame, len(self.frames))) + b"\n")
                stream.flush()
                os.fsync(stream.fileno())
        finally:
            os.close(fd)

    def packed_payloads(self) -> tuple[ArtifactPayload, ...]:
        if self.packed is None:
            self.packed = pack_frames(self.root / "packed", self.frames)
        return self.packed

    def receipt(self, channel: str, value: JSONObject) -> str:
        return self.retain(
            channel, canonical_bytes(value), critical=False, trust="trusted_control_fact"
        )

    def incomplete(self, channel: str, reason: str) -> None:
        self.channels[channel] = "incomplete"
        if reason not in self.reasons:
            self.reasons.append(reason)

    def close_channel(self, channel: str) -> None:
        if self.channels.get(channel) == "collecting":
            self.channels[channel] = "complete"

    def seal(self, *, terminal: bool, quiescence: bool, teardown: bool) -> CaptureManifest:
        required = (
            "provider_raw",
            "broker_requests",
            "broker_results",
            "client_outgoing",
            "supervisor",
        )
        channels = {name: self.channels.get(name, "missing") for name in required}
        channels.update(self.channels)
        normalized = {
            name: value if value in {"complete", "corrupt", "missing"} else "incomplete"
            for name, value in channels.items()
        }
        complete = (
            terminal
            and quiescence
            and teardown
            and all(normalized[name] == "complete" for name in required)
        )
        self.closed = True
        return CaptureManifest.model_validate(
            {
                "complete": complete,
                "channels": normalized,
                "raw_artifact_ids": [payload.artifact_id for payload in self.packed_payloads()],
                "terminal_observed": terminal,
                "quiescence_verified": quiescence,
                "teardown_verified": teardown,
                "reasons": self.reasons,
            }
        )


def raw_digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
