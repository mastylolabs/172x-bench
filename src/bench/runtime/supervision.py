"""One absolute deadline and bounded live-handle subprocess supervision."""

import os
import selectors
import subprocess
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import IO

from bench.exceptions import BenchError


@dataclass(frozen=True, slots=True)
class Deadline:
    absolute: float

    def remaining(self, ceiling: float | None = None) -> float:
        remaining = self.absolute - time.monotonic()
        if remaining <= 0:
            raise BenchError("DEADLINE_EXCEEDED")
        return remaining if ceiling is None else min(ceiling, remaining)

    def bounded(self, ceiling: float) -> "Deadline":
        return Deadline(min(self.absolute, time.monotonic() + ceiling))


@dataclass(frozen=True, slots=True)
class ProcessOutput:
    exit_code: int
    stdout: bytes
    stderr: bytes


class ProcessCaptureError(BenchError):
    """A safe error code with the exact observed bounded output prefixes."""

    def __init__(self, code: str, prefix: ProcessOutput) -> None:
        super().__init__(code)
        self.prefix = prefix


class ProcessSupervisor:
    """Only current Popen handles authorize host termination; never persisted PIDs."""

    def __init__(self) -> None:
        self.live: set[subprocess.Popen[bytes]] = set()
        self.cancel_check: Callable[[], bool] | None = None

    def start(
        self, argv: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None
    ) -> subprocess.Popen[bytes]:
        process = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=cwd,
            env=env,
            close_fds=True,
        )
        self.live.add(process)
        return process

    def stop(self, process: subprocess.Popen[bytes], deadline: Deadline) -> bool:
        if process not in self.live:
            raise BenchError("PROCESS_HANDLE_NOT_OWNED")
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=deadline.remaining(0.2))
        except BenchError:
            process.kill()
            return self._reaped(process)
        except subprocess.TimeoutExpired:
            process.kill()
            try:
                process.wait(timeout=deadline.remaining())
            except BenchError:
                return self._reaped(process)
            except subprocess.TimeoutExpired:
                return False
        self.live.discard(process)
        return True

    def _reaped(self, process: subprocess.Popen[bytes]) -> bool:
        if process.poll() is None:
            return False
        self.live.discard(process)
        return True

    def run(
        self, argv: list[str], deadline: Deadline, *, data: bytes = b"", output_limit: int = 1048576
    ) -> ProcessOutput:
        process = self.start(argv, env={"PATH": "/opt/homebrew/bin:/usr/bin:/bin"})
        try:
            return self._collect(process, data, deadline, output_limit)
        finally:
            if process.poll() is None:
                # Failed cleanup leaves the owned live handle registered; the controller
                # reports unknown termination while preserving the capture error.
                with suppress(BenchError, OSError, subprocess.SubprocessError):
                    self.stop(process, deadline)
            else:
                self.live.discard(process)
            for pipe in (process.stdin, process.stdout, process.stderr):
                if pipe is not None:
                    pipe.close()

    def _collect(
        self, process: subprocess.Popen[bytes], data: bytes, deadline: Deadline, limit: int
    ) -> ProcessOutput:
        assert process.stdin is not None and process.stdout is not None
        assert process.stderr is not None
        buffers: dict[str, bytearray] = {"stdout": bytearray(), "stderr": bytearray()}
        try:
            self._streams(process, data, deadline, limit, buffers)
            code = process.wait(timeout=deadline.remaining())
        except (BenchError, OSError, subprocess.SubprocessError) as exc:
            code_name = exc.code if isinstance(exc, BenchError) else "PROCESS_CAPTURE_FAILED"
            prefix = ProcessOutput(-1, bytes(buffers["stdout"]), bytes(buffers["stderr"]))
            raise ProcessCaptureError(code_name, prefix) from exc
        return ProcessOutput(code, bytes(buffers["stdout"]), bytes(buffers["stderr"]))

    def _streams(
        self,
        process: subprocess.Popen[bytes],
        data: bytes,
        deadline: Deadline,
        limit: int,
        buffers: dict[str, bytearray],
    ) -> None:
        assert process.stdin is not None and process.stdout is not None
        assert process.stderr is not None
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ, "stdout")
            selector.register(process.stderr, selectors.EVENT_READ, "stderr")
            if data:
                selector.register(process.stdin, selectors.EVENT_WRITE, "stdin")
            else:
                process.stdin.close()
            offset = 0
            while selector.get_map():
                self._check_cancel()
                for key, _event in selector.select(deadline.remaining(0.05)):
                    if key.data == "stdin":
                        offset = self._send(process.stdin, data, offset)
                        if offset == len(data):
                            selector.unregister(key.fileobj)
                            process.stdin.close()
                    else:
                        chunk = os.read(key.fd, 65536)
                        if not chunk:
                            selector.unregister(key.fileobj)
                        else:
                            self._append(buffers[str(key.data)], chunk, limit)

    def _check_cancel(self) -> None:
        if self.cancel_check is not None and self.cancel_check():
            raise BenchError("CANCELLED")

    @staticmethod
    def _send(pipe: IO[bytes], data: bytes, offset: int) -> int:
        os.set_blocking(pipe.fileno(), False)
        try:
            count = os.write(pipe.fileno(), data[offset : offset + 4096])
        except BlockingIOError:
            return offset
        return offset + count

    @staticmethod
    def _append(buffer: bytearray, chunk: bytes, limit: int) -> None:
        if len(buffer) + len(chunk) > limit:
            buffer.extend(chunk[: max(0, limit - len(buffer))])
            raise BenchError("PROCESS_OUTPUT_OVERFLOW")
        buffer.extend(chunk)
