"""Actual pinned Codex app-server executor; normal execution requires reviewed admission."""

import platform
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import cast
from uuid import uuid4

from bench.adapters.auth_reference import AuthReference
from bench.adapters.binary_identity import binary_digest
from bench.adapters.controls import invocation
from bench.adapters.qualification import QualificationContract
from bench.adapters.registry import BINARY_SHA256, get_profile, source_inventory, tool_definitions
from bench.adapters.rpc import AppServerRPC
from bench.exceptions import BenchError
from bench.jsonio import canonical_bytes
from bench.models import AdapterProfile, ArtifactPayload, AttemptResult, CaptureManifest
from bench.protocols import AttemptContext, ExecutionResult, PreparedRetirement
from bench.runtime.broker import ToolBroker
from bench.runtime.cancellation import cancellation_requested, request_cancel
from bench.runtime.capture import CaptureJournal
from bench.runtime.guest import GuestRuntime
from bench.runtime.observers import IsolatedObservers
from bench.runtime.ownership import RuntimeRoot, retire_private_tree
from bench.runtime.recovery import recover_owned
from bench.runtime.retirement import prepare_retirement, retire_prepared
from bench.runtime.supervision import Deadline, ProcessSupervisor
from bench.types import JSONObject, JSONValue


@dataclass(slots=True)
class LiveSession:
    context: AttemptContext
    journal: CaptureJournal
    runtime: GuestRuntime
    supervisor: ProcessSupervisor
    host: subprocess.Popen[bytes] | None = None
    rpc: AppServerRPC | None = None
    auth: AuthReference | None = None
    cancelled: bool = False
    root: RuntimeRoot | None = None

    def check_cancelled(self) -> bool:
        if self.root is not None and cancellation_requested(
            self.root.path, self.context.attempt.attempt_id
        ):
            self.cancelled = True
        return self.cancelled


class CodexExecutor:
    def __init__(
        self,
        binary_path: Path | None = None,
        docker_path: Path | None = None,
        auth_target: Path | None = None,
    ) -> None:
        self.binary_path, self.docker_path, self.auth_target = binary_path, docker_path, auth_target
        self._live: dict[str, LiveSession] = {}
        self._sealed: dict[str, ExecutionResult] = {}

    @property
    def profile(self) -> AdapterProfile:
        return get_profile()

    def execute(self, context: AttemptContext) -> ExecutionResult:
        started = time.monotonic()
        if not self.profile.admitted:
            raise BenchError("PROFILE_NOT_ADMITTED")
        return self._execute(context, qualification=None, outer_start=started)

    def execute_qualified(
        self, context: AttemptContext, scope: QualificationContract
    ) -> ExecutionResult:
        """Root-only qualification contract; no normal profile/capability claim is changed."""
        started = time.monotonic()
        self._validate_context(context)
        scope.reserve(context)
        return self._execute(context, qualification=scope, outer_start=started)

    def _validate_context(self, context: AttemptContext) -> None:
        profile = self.profile
        if context.plan.profile.implementation_sha256 != profile.implementation_sha256:
            raise BenchError("PROFILE_IMPLEMENTATION_DRIFT")
        if (
            context.plan.configured_model_id != "gpt-6.1-sol"
            or context.plan.configured_reasoning_setting != "low"
        ):
            raise BenchError("UNSUPPORTED_PROFILE")
        allowance = context.plan.allowance
        if (
            allowance.hard_money_cap
            or allowance.hard_token_cap
            or allowance.hard_provider_request_cap
        ):
            raise BenchError("CAP_UNENFORCEABLE")
        if allowance.per_attempt_wall_seconds != 60:
            raise BenchError("PROFILE_WALL_BOUND_UNSUPPORTED")
        if platform.system() != "Darwin" or platform.machine() != "arm64":
            raise BenchError("UNSUPPORTED_PLATFORM")

    def _paths(self) -> tuple[Path, Path, Path]:
        binary = self.binary_path or self._which("codex")
        docker = self.docker_path or self._which("docker")
        auth = self.auth_target or Path.home() / ".codex" / "auth.json"
        if binary_digest(binary) != BINARY_SHA256:
            raise BenchError("BINARY_IDENTITY_DRIFT")
        return binary, docker, auth

    @staticmethod
    def _which(name: str) -> Path:
        path = shutil.which(name)
        if path is None:
            raise BenchError("DEPENDENCY_UNAVAILABLE")
        return Path(path).resolve(strict=True)

    def _execute(
        self,
        context: AttemptContext,
        *,
        qualification: QualificationContract | None,
        outer_start: float,
    ) -> ExecutionResult:
        try:
            self._validate_context(context)
            binary, docker, auth = self._paths()
        except (BenchError, OSError) as exc:
            return self._preflight_failure(context, exc, outer_start)
        deadline = Deadline(min(context.absolute_deadline, outer_start + 60))
        owned_root = RuntimeRoot(context, self.profile.implementation_sha256)
        root = owned_root.path
        journal = CaptureJournal(root / "capture")
        supervisor = ProcessSupervisor()
        runtime = GuestRuntime(
            docker,
            context.workspace_id,
            context.attempt.attempt_id,
            journal,
            deadline,
            supervisor,
            owned_root.resources,
            nonce=cast(str, owned_root.marker["nonce"]),
        )
        session = LiveSession(context, journal, runtime, supervisor, root=owned_root)
        runtime.cancel_check = session.check_cancelled
        supervisor.cancel_check = session.check_cancelled
        self._initial_receipts(owned_root, journal, qualification)
        self._live[context.attempt.attempt_id] = session
        observers = IsolatedObservers(runtime, context.case.manifest, journal)
        broker = ToolBroker(runtime, observers, journal)
        process, terminal, quiescence, teardown = "failed_to_start", False, False, False
        final = None
        error: str | None = None
        try:
            rpc = self._setup(session, binary, auth, root, broker, outer_start)
            process = "running"
            self._turn(session, rpc, context, outer_start)
            runtime.deadline = deadline
            terminal = rpc.terminal is not None
            broker.closed = True
            runtime.pause()
            quiescence = True
            final = broker.snapshot()
            observers.grade(final)
            self._close_client(session)
            rpc.reconcile()
            process = "finished"
        except (BenchError, OSError, UnicodeError, subprocess.SubprocessError) as exc:
            error = exc.code if isinstance(exc, BenchError) else "RUNTIME_EXTERNAL_FAILURE"
            journal.incomplete("supervisor", error)
            process = self._failure_process(session.cancelled, error)
        finally:
            broker.closed = True
            journal.emergency = True
            supervisor.cancel_check = None
            runtime.deadline = deadline
            teardown = self._teardown(session)
            if not teardown:
                process = "termination_unknown"
            self._live.pop(context.attempt.attempt_id, None)
        elapsed = time.monotonic() - outer_start
        process = self._wall_process(process, elapsed, journal)
        if teardown:
            for channel in ("supervisor", "docker_stdout", "docker_stderr", "snapshot_source"):
                journal.close_channel(channel)
        owned_root.update(sealed=True)
        capture = journal.seal(terminal=terminal, quiescence=quiescence, teardown=teardown)
        result = AttemptResult.model_validate(
            {
                "attempt_id": context.attempt.attempt_id,
                "process": process,
                "capture": capture,
                "final_snapshot": final,
                "checks": broker.checks,
                "tool_requests": broker.requests,
                "handoff": broker.handoff,
                "provider_model_observed": self._model_observed(session),
                "elapsed_seconds": elapsed,
                "origin": "bench_observed",
                "runtime_inventory": self._runtime_inventory(owned_root, runtime, observers),
                "semantic_observations": observers.semantic_observations,
                "provider_model_unavailable_reason": (
                    "Pinned protocol exposes configured model only; executed model/build unknown."
                ),
                "usage_tokens": session.rpc.observed_usage() if session.rpc is not None else None,
                "monetary_amount": None,
            }
        )
        execution = self._bounded_execution(result, journal, outer_start)
        self._sealed[context.attempt.attempt_id] = execution
        return execution

    @staticmethod
    def _bounded_execution(
        result: AttemptResult, journal: CaptureJournal, outer_start: float
    ) -> ExecutionResult:
        from bench.runtime.result_bounds import bounded_result

        result = bounded_result(result)
        elapsed = time.monotonic() - outer_start
        process = CodexExecutor._wall_process(result.process, elapsed, journal)
        capture = result.capture.model_copy(
            update={"reasons": list(dict.fromkeys([*result.capture.reasons, *journal.reasons]))}
        )
        if elapsed > 60:
            capture = capture.model_copy(update={"complete": False})
        result = result.model_copy(
            update={"elapsed_seconds": elapsed, "process": process, "capture": capture}
        )
        return ExecutionResult(result, journal.packed_payloads())

    def _initial_receipts(
        self,
        root: RuntimeRoot,
        journal: CaptureJournal,
        qualification: QualificationContract | None,
    ) -> None:
        journal.receipt("runtime_owner", root.marker)
        journal.receipt("implementation_source_inventory", source_inventory())
        journal.receipt("qualification_lane", self._qualification_receipt(qualification))

    @staticmethod
    def _runtime_inventory(
        root: RuntimeRoot, runtime: GuestRuntime, observers: IsolatedObservers
    ) -> list[JSONObject]:
        return [
            *runtime.inventory(),
            root.identity(),
            {
                "kind": "owned_control_state",
                "host_closed": root.inventory["host_closed"],
                "host_start_requested": root.inventory["host_start_requested"],
            },
            {
                "kind": "observer_python",
                "identities": cast(list[JSONValue], observers.python_identities),
            },
        ]

    @staticmethod
    def _qualification_receipt(scope: QualificationContract | None) -> JSONObject:
        if scope is None:
            return {"qualification": False}
        return {
            "qualification": True,
            "scope_id": scope.scope_id,
            "authority_artifact_sha256": scope.authority_artifact_sha256,
            "implementation_sha256": scope.implementation_sha256,
            "case_manifest_sha256": scope.case_manifest_sha256,
            "rendered_context_sha256": scope.rendered_context_sha256,
            "maximum_turns": 1,
            "expires_at_epoch": scope.expires_at_epoch,
        }

    @staticmethod
    def _failure_process(cancelled: bool, error: str) -> str:
        if error == "CANCELLED":
            return "cancelled"
        if error in {"DEADLINE_EXCEEDED", "CLIENT_PHASE_TIMEOUT"}:
            return "timed_out"
        return "cancelled" if cancelled else "interrupted"

    @staticmethod
    def _wall_process(process: str, elapsed: float, journal: CaptureJournal) -> str:
        if elapsed <= 60:
            return process
        journal.incomplete("supervisor", "OUTER_WALL_OVERRUN")
        return "timed_out" if process == "finished" else process

    def _setup(
        self,
        session: LiveSession,
        binary: Path,
        auth_target: Path,
        root: Path,
        broker: ToolBroker,
        started: float,
    ) -> AppServerRPC:
        setup_deadline = Deadline(min(session.runtime.deadline.absolute, started + 10))
        assert session.root is not None
        session.root.update(auth_target=str(auth_target))
        session.journal.receipt("supervisor", {"operation": "opaque_auth_reference_intent"})
        session.auth = AuthReference(root / "private-client", auth_target)
        session.root.update(
            auth_target=str(auth_target),
            auth_reference={
                "device": session.auth.reference_identity[0],
                "inode": session.auth.reference_identity[1],
                "directory_device": session.auth.directory_identity[0],
                "directory_inode": session.auth.directory_identity[1],
            },
        )
        cwd = root / "trusted-cwd"
        cwd.mkdir(mode=0o700)
        argv, environment = invocation(binary, session.auth.private)
        session.journal.receipt(
            "supervisor",
            {
                "operation": "official_client_start_intent",
                "binary_sha256": BINARY_SHA256,
                "environment_keys": cast(list[JSONValue], sorted(environment)),
                "deadline": setup_deadline.absolute,
            },
        )
        session.root.update(host_start_requested=True)
        session.host = session.supervisor.start(argv, cwd=cwd, env=environment)
        session.root.update(host_pid=session.host.pid)
        rpc = AppServerRPC(session.host, session.journal, broker, session.runtime.deadline)
        session.rpc = rpc
        rpc.call(
            "initialize",
            {
                "clientInfo": {"name": "172x-bench", "version": "0.1.0"},
                "capabilities": {"experimentalApi": True},
            },
            setup_deadline,
        )
        rpc.send({"method": "initialized", "params": {}})
        rpc.call("config/read", {"includeLayers": False, "cwd": str(cwd)}, setup_deadline)
        rpc.call("mcpServerStatus/list", {}, setup_deadline)
        rpc.call("account/read", {"refreshToken": False}, setup_deadline)
        session.runtime.deadline = setup_deadline
        session.runtime.setup()
        broker.seed(session.context.case.manifest.fixture_files)
        if (
            broker.latest is None
            or broker.latest.digest != session.context.case.initial_snapshot.digest
        ):
            raise BenchError("INITIAL_SNAPSHOT_MISMATCH")
        session.runtime.deadline = rpc.deadline
        setup_deadline.remaining()
        return rpc

    def _turn(
        self, session: LiveSession, rpc: AppServerRPC, context: AttemptContext, started: float
    ) -> None:
        setup = Deadline(min(rpc.deadline.absolute, started + 10))
        thread = rpc.call(
            "thread/start",
            {
                "model": context.plan.configured_model_id,
                "approvalPolicy": "never",
                "sandbox": "read-only",
                "ephemeral": True,
                "environments": [],
                "baseInstructions": context.instruction_text,
                "developerInstructions": context.case.context.rendered_text,
                "allowProviderModelFallback": False,
                "dynamicTools": cast(list[JSONValue], tool_definitions()),
                "experimentalRawEvents": True,
            },
            setup,
        )
        self._bind_thread(rpc, thread, context.plan.configured_model_id)
        rpc.call(
            "account/read",
            {"refreshToken": False},
            setup,
        )
        phase = Deadline(min(rpc.deadline.absolute, started + 50, time.monotonic() + 45))
        session.runtime.deadline = phase
        session.journal.receipt(
            "supervisor",
            {
                "operation": "one_turn_reservation",
                "maximum_turns": 1,
                "absolute_phase_deadline": phase.absolute,
            },
        )
        setup.remaining()
        prompt = self._prompt(context)
        setup.remaining()
        turn = rpc.call(
            "turn/start",
            {
                "threadId": rpc.thread_id,
                "environments": [],
                "input": [{"type": "text", "text": prompt, "textElements": []}],
                "effort": "low",
            },
            phase,
            dispatch_deadline=setup,
        )
        record = turn.get("turn")
        if not isinstance(record, dict) or not isinstance(record.get("id"), str):
            raise BenchError("TURN_START_IDENTITY_UNKNOWN")
        rpc.turn_id = str(record["id"])
        while rpc.terminal is None:
            if session.check_cancelled():
                raise BenchError("CANCELLED")
            rpc.pump(phase)
        phase.remaining()
        if rpc.terminal.get("status") != "completed":
            raise BenchError("TURN_NOT_COMPLETED")

    @staticmethod
    def _bind_thread(rpc: AppServerRPC, thread: JSONObject, configured_model: str) -> None:
        record = thread.get("thread")
        if not isinstance(record, dict):
            raise BenchError("THREAD_ENVIRONMENT_DRIFT")
        valid = (
            record.get("environments") == [],
            thread.get("instructionSources") == [],
            isinstance(record.get("id"), str),
            thread.get("model") == configured_model,
            thread.get("approvalPolicy") == "never",
            thread.get("sandbox") == {"type": "readOnly", "networkAccess": False},
            record.get("ephemeral") is True,
        )
        if not all(valid):
            raise BenchError("THREAD_ENVIRONMENT_DRIFT")
        rpc.thread_id = str(record["id"])
        rpc.journal.receipt(
            "thread_controls",
            {
                "configured_model_echo": configured_model,
                "executed_model": "unknown",
                "approval_policy": "never",
                "sandbox": "read-only",
                "network_access": False,
                "environments_empty": True,
                "instruction_sources_empty": True,
            },
        )

    @staticmethod
    def _prompt(context: AttemptContext) -> str:
        text = context.case.manifest.task
        for label, reference_content in context.reference_inputs:
            text += "\n\nApproved reference " + label + ":\n" + reference_content.decode("utf-8")
        if len(text.encode("utf-8")) > 524288:
            raise BenchError("PROVIDER_INPUT_BOUND")
        return text

    def _close_client(self, session: LiveSession) -> None:
        if session.host is None or session.rpc is None:
            return
        if session.root is not None and session.root.inventory.get("host_closed") is True:
            return
        self._close_client_handle(session)
        session.rpc.close()
        for pipe in (session.host.stdin, session.host.stdout, session.host.stderr):
            if pipe is not None and not pipe.closed:
                pipe.close()
        if session.root is not None:
            session.root.update(host_closed=True)

    def _close_client_handle(self, session: LiveSession) -> None:
        assert session.host is not None and session.rpc is not None
        if session.host.stdin is not None and not session.host.stdin.closed:
            session.host.stdin.close()
        try:
            self._drain_client(session)
        except BenchError:
            session.journal.incomplete("provider_raw", "CLIENT_CLOSURE_PREFIX_INCOMPLETE")
        if not session.supervisor.stop(session.host, session.runtime.deadline):
            raise BenchError("CLIENT_TERMINATION_UNKNOWN")
        if not session.rpc.drain(session.runtime.deadline):
            session.journal.incomplete("provider_raw", "CLIENT_CLOSURE_PREFIX_INCOMPLETE")
        session.journal.receipt(
            "client_stream_closure",
            {
                "stdout_eof": session.rpc.stdout_eof,
                "stderr_eof": session.rpc.stderr_eof,
                "truncated_bytes": len(session.rpc.buffer),
                "queued_frames": len(session.rpc.frames),
            },
        )

    @staticmethod
    def _drain_client(session: LiveSession) -> None:
        assert session.host is not None and session.rpc is not None
        session.rpc.drain(session.runtime.deadline.bounded(0.5), require_eof=False)

    def _teardown(self, session: LiveSession) -> bool:
        closed = True
        try:
            self._close_client(session)
        except (BenchError, OSError, subprocess.SubprocessError):
            closed = False
            session.journal.incomplete("supervisor", "CLIENT_TERMINATION_UNKNOWN")
        closed = self._reap_control_handles(session) and closed
        try:
            session.runtime.teardown()
        except (BenchError, OSError, subprocess.SubprocessError):
            closed = False
            session.journal.incomplete("supervisor", "GUEST_TERMINATION_UNKNOWN")
        if session.auth is not None and closed:
            try:
                session.journal.receipt("auth_reference_cleanup", session.auth.close())
                retire_private_tree(session.auth.private)
                if session.root is not None:
                    retire_private_tree(session.root.path / "trusted-cwd")
            except (BenchError, OSError):
                closed = False
                session.journal.incomplete("supervisor", "AUTH_REFERENCE_CLEANUP_UNKNOWN")
        return closed

    @staticmethod
    def _reap_control_handles(session: LiveSession) -> bool:
        closed = True
        for handle in list(session.supervisor.live):
            try:
                closed = session.supervisor.stop(handle, session.runtime.deadline) and closed
            except (BenchError, OSError, subprocess.SubprocessError):
                closed = False
        if closed:
            session.runtime.control_pending = False
            session.runtime._publish_inventory()
        return closed

    @staticmethod
    def _model_observed(session: LiveSession) -> str | None:
        if session.rpc is None:
            return None
        return session.rpc.observed_model

    def cancel(self, context: AttemptContext) -> ExecutionResult:
        request_cancel(context)
        session = self._live.get(context.attempt.attempt_id)
        if session is None:
            return self.recover(context)
        # Never race the live owner by invoking its mutable Docker/RPC supervisor.
        # Its polling loop observes the durable intent and stops/reaps its handles.
        session.cancelled = True
        receipt = ArtifactPayload(
            str(uuid4()),
            "cancel_intent",
            canonical_bytes(
                {
                    "schema_version": 1,
                    "attempt_id": context.attempt.attempt_id,
                    "requested": True,
                }
            ),
            "bench_observed",
            "trusted_control_fact",
        )
        return self._incomplete(
            context,
            "termination_unknown",
            "CANCEL_INTENT_PENDING_LIVE_OWNER",
            [*session.runtime.inventory(), session.root.identity()]
            if session.root is not None
            else session.runtime.inventory(),
            (receipt,),
        )

    def recover(self, context: AttemptContext) -> ExecutionResult:
        docker = self.docker_path or self._which("docker")
        execution = recover_owned(context, docker)
        self._sealed[context.attempt.attempt_id] = execution
        return execution

    def prepare_sealed(
        self, context: AttemptContext, execution: ExecutionResult
    ) -> PreparedRetirement | None:
        return prepare_retirement(context, execution)

    def acknowledge_prepared(self, context: AttemptContext, intent: JSONObject) -> None:
        retire_prepared(context, intent)
        self._sealed.pop(context.attempt.attempt_id, None)

    @staticmethod
    def _preflight_failure(
        context: AttemptContext, error: BenchError | OSError, started: float
    ) -> ExecutionResult:
        reason = error.code if isinstance(error, BenchError) else "PREFLIGHT_DEPENDENCY_FAILURE"
        return ExecutionResult(
            AttemptResult(
                attempt_id=context.attempt.attempt_id,
                process="failed_to_start",
                capture=CaptureManifest(
                    complete=False,
                    channels={},
                    raw_artifact_ids=[],
                    terminal_observed=False,
                    quiescence_verified=True,
                    teardown_verified=True,
                    reasons=[reason],
                ),
                final_snapshot=None,
                elapsed_seconds=time.monotonic() - started,
                origin=context.attempt.origin,
                runtime_inventory=[
                    {"kind": "preflight", "external_effects": False, "runtime_root_created": False}
                ],
            )
        )

    @staticmethod
    def _incomplete(
        context: AttemptContext,
        process: str,
        reason: str,
        inventory: list[JSONObject],
        artifacts: tuple[ArtifactPayload, ...] = (),
    ) -> ExecutionResult:
        capture = CaptureManifest(
            complete=False,
            channels={"provider_raw": "incomplete"},
            raw_artifact_ids=[item.artifact_id for item in artifacts],
            terminal_observed=False,
            quiescence_verified=False,
            teardown_verified=process == "cancelled",
            reasons=[reason],
        )
        result = AttemptResult.model_validate(
            {
                "attempt_id": context.attempt.attempt_id,
                "process": process,
                "capture": capture,
                "final_snapshot": None,
                "elapsed_seconds": 0.0,
                "origin": "bench_observed",
                "runtime_inventory": inventory,
            }
        )
        return ExecutionResult(result, artifacts)
