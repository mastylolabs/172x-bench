"""Internal root-scoped no-model guard probe. Cold doctor never calls this module."""

import math
import platform
import subprocess
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from bench.adapters.auth_reference import AuthReference
from bench.adapters.binary_identity import binary_digest
from bench.adapters.controls import invocation
from bench.adapters.qualification import _new_durable
from bench.adapters.registry import BINARY_SHA256, implementation_hash
from bench.adapters.rpc import AppServerRPC
from bench.exceptions import BenchError
from bench.jsonio import canonical_bytes
from bench.models import ArtifactPayload
from bench.runtime.capture import CaptureJournal
from bench.runtime.ownership import retire_private_tree
from bench.runtime.supervision import Deadline, ProcessSupervisor
from bench.types import JSONObject


@dataclass(frozen=True, slots=True)
class GuardProbeContract:
    scope_id: str
    implementation_sha256: str
    authority_artifact_sha256: str
    expires_at_epoch: float
    schema_version: int = 1
    maximum_turns: int = 0

    def reserve(self) -> Path:
        if type(self.expires_at_epoch) is not float or not math.isfinite(self.expires_at_epoch):
            raise BenchError("GUARD_PROBE_SCOPE_INVALID")
        valid = (
            type(self.schema_version) is int,
            self.schema_version == 1,
            type(self.maximum_turns) is int,
            self.maximum_turns == 0,
            type(self.expires_at_epoch) is float,
            math.isfinite(self.expires_at_epoch),
            time.time() <= self.expires_at_epoch <= time.time() + 3600,
            self.implementation_sha256 == implementation_hash(),
        )
        if not all(valid):
            raise BenchError("GUARD_PROBE_SCOPE_INVALID")
        _digest_identities(
            (self.scope_id, self.implementation_sha256, self.authority_artifact_sha256)
        )
        root = Path(tempfile.gettempdir()) / ("172x-bench-account-probe-" + self.scope_id)
        try:
            root.mkdir(mode=0o700)
        except FileExistsError as exc:
            raise BenchError("GUARD_PROBE_ALREADY_CONSUMED") from exc
        _new_durable(root / "owner.json", canonical_bytes(asdict(self)))
        return root


def _digest_identities(identities: tuple[str, ...]) -> None:
    for identity in identities:
        if (
            not isinstance(identity, str)
            or len(identity) != 64
            or any(char not in "0123456789abcdef" for char in identity)
        ):
            raise BenchError("GUARD_PROBE_IDENTITY_INVALID")


@dataclass(frozen=True, slots=True)
class GuardProbeResult:
    guard_receipt: JSONObject | None
    teardown_verified: bool
    elapsed_seconds: float
    runtime_root: str
    artifacts: tuple[ArtifactPayload, ...]
    failure_code: str | None


def run_guard_probe(scope: GuardProbeContract, binary: Path, auth_target: Path) -> GuardProbeResult:
    """Only an explicit reviewed root call may execute this genuine no-model probe."""
    started = time.monotonic()
    if platform.system() != "Darwin" or platform.machine() != "arm64":
        raise BenchError("UNSUPPORTED_PLATFORM")
    if binary_digest(binary) != BINARY_SHA256:
        raise BenchError("BINARY_IDENTITY_DRIFT")
    root = scope.reserve()
    journal = CaptureJournal(root / "capture", limit=1048576)
    supervisor = ProcessSupervisor()
    deadline = Deadline(started + 20)
    guard, failure, closed = _probe_session(
        root, binary, auth_target, started, deadline, supervisor, journal
    )
    if time.monotonic() - started > 20:
        failure = "GUARD_PROBE_WALL_OVERRUN"
    journal.receipt(
        "guard_probe_result",
        {
            "maximum_turns": 0,
            "thread_requests": 0,
            "docker_operations": 0,
            "teardown_verified": closed,
            "failure_code": failure,
        },
    )
    return GuardProbeResult(
        guard, closed, time.monotonic() - started, str(root), journal.packed_payloads(), failure
    )


def _probe_session(
    root: Path,
    binary: Path,
    auth_target: Path,
    started: float,
    deadline: Deadline,
    supervisor: ProcessSupervisor,
    journal: CaptureJournal,
) -> tuple[JSONObject | None, str | None, bool]:
    host: subprocess.Popen[bytes] | None = None
    reference: AuthReference | None = None
    rpc: AppServerRPC | None = None
    guard, failure, closed = None, None, False
    try:
        journal.receipt(
            "supervisor",
            {
                "operation": "guard_probe_auth_reference_intent",
                "maximum_turns": 0,
                "docker_operations": 0,
            },
        )
        reference = AuthReference(root / "private-client", auth_target)
        cwd = root / "trusted-cwd"
        cwd.mkdir(mode=0o700)
        argv, environment = invocation(binary, reference.private)
        journal.receipt(
            "supervisor",
            {"operation": "guard_probe_client_start_intent", "binary_sha256": BINARY_SHA256},
        )
        host = supervisor.start(argv, cwd=cwd, env=environment)
        rpc = AppServerRPC(host, journal, None, deadline)
        guard = _guard_calls(rpc, Deadline(min(deadline.absolute, started + 10)))
    except (BenchError, OSError, subprocess.SubprocessError) as exc:
        failure = exc.code if isinstance(exc, BenchError) else "GUARD_PROBE_EXTERNAL_FAILURE"
        journal.incomplete("supervisor", failure)
    finally:
        journal.emergency = True
        closed = _close_probe(supervisor, host, rpc, reference, deadline, root, journal)
    if failure is None and "GUARD_PROBE_CLOSURE_INCOMPLETE" in journal.reasons:
        failure = "GUARD_PROBE_CLOSURE_INCOMPLETE"
    return guard, failure, closed


def _guard_calls(rpc: AppServerRPC, deadline: Deadline) -> JSONObject:
    rpc.call(
        "initialize",
        {
            "clientInfo": {"name": "172x-bench-guard-probe", "version": "0.1.0"},
            "capabilities": {"experimentalApi": True},
        },
        deadline,
    )
    rpc.send({"method": "initialized", "params": {}}, deadline)
    rpc.call("config/read", {"includeLayers": False}, deadline)
    rpc.call("mcpServerStatus/list", {}, deadline)
    receipt = rpc.call("account/read", {"refreshToken": False}, deadline)
    if set(rpc.methods.values()) != {
        "initialize",
        "config/read",
        "mcpServerStatus/list",
        "account/read",
    }:
        raise BenchError("GUARD_PROBE_METHOD_DRIFT")
    return receipt


def _close_probe(
    supervisor: ProcessSupervisor,
    host: subprocess.Popen[bytes] | None,
    rpc: AppServerRPC | None,
    reference: AuthReference | None,
    deadline: Deadline,
    root: Path,
    journal: CaptureJournal,
) -> bool:
    try:
        if not _close_probe_host(supervisor, host, rpc, deadline):
            return False
        if reference is not None:
            journal.receipt("auth_reference_cleanup", reference.close())
            retire_private_tree(reference.private)
        _retire_cwd(root / "trusted-cwd")
        journal.receipt("supervisor", {"operation": "guard_probe_owned_teardown", "verified": True})
        return True
    except (BenchError, OSError, subprocess.SubprocessError):
        journal.incomplete("supervisor", "GUARD_PROBE_TERMINATION_UNKNOWN")
        return False


def _retire_cwd(path: Path) -> None:
    try:
        path.lstat()
    except FileNotFoundError:
        return
    retire_private_tree(path)


def _close_probe_host(
    supervisor: ProcessSupervisor,
    host: subprocess.Popen[bytes] | None,
    rpc: AppServerRPC | None,
    deadline: Deadline,
) -> bool:
    if host is None:
        return True
    if host.stdin is not None and not host.stdin.closed:
        host.stdin.close()
    if not supervisor.stop(host, deadline):
        return False
    if rpc is not None:
        if not rpc.drain(deadline):
            journal = rpc.journal
            journal.incomplete("supervisor", "GUARD_PROBE_CLOSURE_INCOMPLETE")
        rpc.journal.receipt(
            "client_stream_closure",
            {
                "stdout_eof": rpc.stdout_eof,
                "stderr_eof": rpc.stderr_eof,
                "truncated_bytes": len(rpc.buffer),
                "queued_frames": len(rpc.frames),
            },
        )
        rpc.close()
    for pipe in (host.stdin, host.stdout, host.stderr):
        if pipe is not None and not pipe.closed:
            pipe.close()
    return True
