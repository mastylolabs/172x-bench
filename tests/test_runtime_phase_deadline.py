"""Inert absolute-phase boundaries: no process, transport, auth, Docker or model action."""

import os
import selectors
import subprocess
from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, cast

import pytest
from core_support import SuccessfulExecutor, create_workspace, freeze_workspace

from bench.adapters import rpc as rpc_module
from bench.adapters.codex import CodexExecutor, LiveSession
from bench.adapters.rpc import AppServerRPC
from bench.exceptions import BenchError
from bench.jsonio import canonical_bytes
from bench.protocols import AttemptContext
from bench.runner import RunService
from bench.runtime.capture import CaptureJournal
from bench.runtime.supervision import Deadline
from bench.types import JSONObject

FRAME = b'{"method":"turn/completed","params":{"fixture":"inert"}}\n'


@dataclass
class Clock:
    now: float = 100.0

    def read(self) -> float:
        return self.now


def inert_rpc(monkeypatch: pytest.MonkeyPatch, queued: bool) -> tuple[AppServerRPC, list[bytes]]:
    rpc = object.__new__(AppServerRPC)
    rpc.frames = deque([FRAME] if queued else [])
    rpc.stdout_eof = False
    routed: list[bytes] = []
    monkeypatch.setattr(rpc, "route", routed.append)
    return rpc, routed


def test_expired_queued_frame_is_not_routed_or_discarded(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = Clock()
    monkeypatch.setattr("bench.runtime.supervision.time.monotonic", clock.read)
    rpc, routed = inert_rpc(monkeypatch, queued=True)
    with pytest.raises(BenchError, match="DEADLINE_EXCEEDED"):
        rpc.pump(Deadline(99.0))
    assert routed == [] and list(rpc.frames) == [FRAME]


def test_expiry_during_read_preserves_new_queued_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = Clock()
    monkeypatch.setattr("bench.runtime.supervision.time.monotonic", clock.read)
    rpc, routed = inert_rpc(monkeypatch, queued=False)

    def read(deadline: Deadline) -> None:
        deadline.remaining()
        rpc.frames.append(FRAME)
        clock.now = 101.0

    monkeypatch.setattr(rpc, "_read", read)
    with pytest.raises(BenchError, match="DEADLINE_EXCEEDED"):
        rpc.pump(Deadline(101.0))
    assert routed == [] and list(rpc.frames) == [FRAME]


def test_expiry_during_processing_cannot_report_pump_completion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = Clock()
    monkeypatch.setattr("bench.runtime.supervision.time.monotonic", clock.read)
    rpc, routed = inert_rpc(monkeypatch, queued=True)

    def route(raw: bytes) -> None:
        routed.append(raw)
        clock.now = 101.0

    monkeypatch.setattr(rpc, "route", route)
    with pytest.raises(BenchError, match="DEADLINE_EXCEEDED"):
        rpc.pump(Deadline(101.0))
    assert routed == [FRAME] and not rpc.frames


@pytest.mark.parametrize("queued", [False, True])
def test_future_deadline_routes_exact_queued_or_new_bytes(
    monkeypatch: pytest.MonkeyPatch, queued: bool
) -> None:
    clock = Clock()
    monkeypatch.setattr("bench.runtime.supervision.time.monotonic", clock.read)
    rpc, routed = inert_rpc(monkeypatch, queued)

    def read(deadline: Deadline) -> None:
        deadline.remaining()
        rpc.frames.append(FRAME)

    monkeypatch.setattr(rpc, "_read", read)
    rpc.pump(Deadline(101.0))
    assert routed == [FRAME] and not rpc.frames


def test_expired_empty_queue_cannot_start_reading(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = Clock()
    monkeypatch.setattr("bench.runtime.supervision.time.monotonic", clock.read)
    rpc, routed = inert_rpc(monkeypatch, queued=False)

    def read(_deadline: Deadline) -> None:
        pytest.fail("Expired phase must refuse before starting a read")

    monkeypatch.setattr(rpc, "_read", read)
    with pytest.raises(BenchError, match="DEADLINE_EXCEEDED"):
        rpc.pump(Deadline(99.0))
    assert routed == [] and not rpc.frames


def test_pre_routing_expiry_leaves_exact_bytes_for_closed_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = Clock()
    monkeypatch.setattr("bench.runtime.supervision.time.monotonic", clock.read)
    rpc, _routed = inert_rpc(monkeypatch, queued=True)
    rpc.broker = None
    rpc.stdout_eof = rpc.stderr_eof = True
    rpc.buffer = bytearray()
    journal = CaptureJournal(tmp_path / "capture")

    def capture(raw: bytes) -> None:
        journal.retain("provider_raw", raw, frame=True)

    monkeypatch.setattr(rpc, "route", capture)
    with pytest.raises(BenchError, match="DEADLINE_EXCEEDED"):
        rpc.pump(Deadline(99.0))
    assert rpc.drain(Deadline(101.0))
    assert [payload.data for payload in journal.payloads] == [FRAME]


@pytest.fixture
def context(tmp_path: Path) -> AttemptContext:
    workspace = create_workspace(tmp_path, ["patch-parse"], repetitions=1)
    freeze_workspace(workspace)
    state = workspace.read()
    assert state.frozen_plan is not None
    _, value = RunService(workspace, SuccessfulExecutor())._reserve(
        state.version, state.frozen_plan.schedule[0], None, 1000.0
    )
    return value


@dataclass
class InertRuntime:
    deadline: Deadline = field(default_factory=lambda: Deadline(1000.0))


@dataclass
class InertSession:
    journal: CaptureJournal
    runtime: InertRuntime = field(default_factory=InertRuntime)

    def check_cancelled(self) -> bool:
        return False


class InertTurnRPC:
    def __init__(self, clock: Clock, journal: CaptureJournal, model: str, expired: bool) -> None:
        self.clock, self.journal, self.model, self.expired = clock, journal, model, expired
        self.deadline = Deadline(1000.0)
        self.thread_id: str | None = None
        self.turn_id: str | None = None
        self.terminal: JSONObject = {"status": "completed"}
        self.pump_calls = 0

    def call(
        self,
        method: str,
        _params: JSONObject,
        deadline: Deadline,
        *,
        dispatch_deadline: Deadline | None = None,
    ) -> JSONObject:
        (dispatch_deadline or deadline).remaining()
        deadline.remaining()
        if method == "thread/start":
            return {
                "thread": {"id": "inert-thread", "environments": [], "ephemeral": True},
                "instructionSources": [],
                "model": self.model,
                "approvalPolicy": "never",
                "sandbox": {"type": "readOnly", "networkAccess": False},
            }
        if method == "account/read":
            return {"decision": "ALLOW"}
        assert method == "turn/start"
        if self.expired:
            self.clock.now = deadline.absolute
        return {"turn": {"id": "inert-turn"}}

    def pump(self, _deadline: Deadline) -> None:
        self.pump_calls += 1
        pytest.fail("The cached terminal skips the loop; completion must still check the phase")


@pytest.mark.parametrize("expired", [False, True])
def test_cached_completed_terminal_still_requires_current_phase(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, context: AttemptContext, expired: bool
) -> None:
    clock = Clock()
    monkeypatch.setattr("bench.runtime.supervision.time.monotonic", clock.read)
    journal = CaptureJournal(tmp_path / "capture")
    session = InertSession(journal)
    rpc = InertTurnRPC(clock, journal, context.plan.configured_model_id, expired)
    executor = CodexExecutor()
    if expired:
        with pytest.raises(BenchError, match="DEADLINE_EXCEEDED"):
            executor._turn(cast(LiveSession, session), cast(AppServerRPC, rpc), context, 100.0)
    else:
        executor._turn(cast(LiveSession, session), cast(AppServerRPC, rpc), context, 100.0)
    assert rpc.pump_calls == 0 and rpc.terminal["status"] == "completed"
    assert session.runtime.deadline.absolute == 145.0


class SetupTurnRPC(InertTurnRPC):
    def __init__(self, clock: Clock, journal: CaptureJournal, model: str) -> None:
        super().__init__(clock, journal, model, expired=False)
        self.dispatch_times: list[float] = []
        self.response_deadlines: list[float] = []
        self.dispatch_deadlines: list[float] = []

    def call(
        self,
        method: str,
        params: JSONObject,
        deadline: Deadline,
        *,
        dispatch_deadline: Deadline | None = None,
    ) -> JSONObject:
        result = super().call(method, params, deadline, dispatch_deadline=dispatch_deadline)
        if method == "account/read":
            self.clock.now = 109.0
        if method == "turn/start":
            self.dispatch_times.append(self.clock.now)
            self.response_deadlines.append(deadline.absolute)
            assert dispatch_deadline is not None
            self.dispatch_deadlines.append(dispatch_deadline.absolute)
        return result


@pytest.mark.parametrize("stage", ["receipt", "prompt"])
@pytest.mark.parametrize("completed_at", [109.5, 110.0, 112.0])
def test_preparation_cannot_dispatch_a_turn_after_setup_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    context: AttemptContext,
    stage: str,
    completed_at: float,
) -> None:
    clock = Clock()
    monkeypatch.setattr("bench.runtime.supervision.time.monotonic", clock.read)
    journal = CaptureJournal(tmp_path / "capture")
    session = InertSession(journal)
    rpc = SetupTurnRPC(clock, journal, context.plan.configured_model_id)
    original_receipt = journal.receipt

    def receipt(channel: str, value: JSONObject) -> str:
        identity = original_receipt(channel, value)
        if stage == "receipt" and value.get("operation") == "one_turn_reservation":
            clock.now = completed_at
        return identity

    def prompt(_context: AttemptContext) -> str:
        if stage == "prompt":
            clock.now = completed_at
        return "Inert fixture prompt"

    monkeypatch.setattr(journal, "receipt", receipt)
    executor = CodexExecutor()
    monkeypatch.setattr(executor, "_prompt", prompt)
    if completed_at >= 110.0:
        with pytest.raises(BenchError, match="DEADLINE_EXCEEDED"):
            executor._turn(cast(LiveSession, session), cast(AppServerRPC, rpc), context, 100.0)
        assert rpc.dispatch_times == []
    else:
        executor._turn(cast(LiveSession, session), cast(AppServerRPC, rpc), context, 100.0)
        assert rpc.dispatch_times == [completed_at]
        assert rpc.dispatch_deadlines == [110.0] and rpc.response_deadlines == [150.0]


def test_shorter_outer_deadline_still_bounds_setup_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, context: AttemptContext
) -> None:
    clock = Clock()
    monkeypatch.setattr("bench.runtime.supervision.time.monotonic", clock.read)
    journal = CaptureJournal(tmp_path / "capture")
    rpc = SetupTurnRPC(clock, journal, context.plan.configured_model_id)
    rpc.deadline = Deadline(109.25)
    executor = CodexExecutor()

    def prompt(_context: AttemptContext) -> str:
        clock.now = 109.5
        return "Inert delayed prompt"

    monkeypatch.setattr(executor, "_prompt", prompt)
    with pytest.raises(BenchError, match="DEADLINE_EXCEEDED"):
        executor._turn(
            cast(LiveSession, InertSession(journal)), cast(AppServerRPC, rpc), context, 100.0
        )
    assert rpc.dispatch_times == []


@dataclass
class InertPipeProcess:
    stdin: IO[bytes]


@pytest.fixture
def outgoing(tmp_path: Path) -> Iterator[tuple[AppServerRPC, int]]:
    reader, writer = os.pipe()
    os.set_blocking(reader, False)
    try:
        with os.fdopen(writer, "wb") as stream:
            rpc = object.__new__(AppServerRPC)
            rpc.process = cast(subprocess.Popen[bytes], InertPipeProcess(stream))
            rpc.journal = CaptureJournal(tmp_path / "outgoing")
            rpc.deadline = Deadline(200.0)
            rpc.next_id = 0
            rpc.methods, rpc.pending_methods, rpc.replies = {}, {}, {}
            yield rpc, reader
    finally:
        os.close(reader)


def assert_pipe_empty(reader: int) -> None:
    with pytest.raises(BlockingIOError):
        os.read(reader, 65536)


def test_expired_dispatch_refuses_before_serializing_or_writing(
    monkeypatch: pytest.MonkeyPatch, outgoing: tuple[AppServerRPC, int]
) -> None:
    clock = Clock(110.0)
    monkeypatch.setattr("bench.runtime.supervision.time.monotonic", clock.read)
    rpc, reader = outgoing

    def serialize(_value: JSONObject) -> bytes:
        pytest.fail("Expired dispatch cannot start serialization")

    monkeypatch.setattr(rpc_module, "canonical_bytes", serialize)
    with pytest.raises(BenchError, match="DEADLINE_EXCEEDED"):
        rpc.send({"method": "inert"}, Deadline(110.0))
    assert rpc.journal.payloads == []
    assert_pipe_empty(reader)


@pytest.mark.parametrize("stage", ["serialization", "capture"])
def test_pre_dispatch_work_cannot_write_after_setup_expiry(
    monkeypatch: pytest.MonkeyPatch, outgoing: tuple[AppServerRPC, int], stage: str
) -> None:
    clock = Clock(109.0)
    monkeypatch.setattr("bench.runtime.supervision.time.monotonic", clock.read)
    rpc, reader = outgoing
    message: JSONObject = {"method": "inert", "params": {"fixture": "benign"}}
    raw = canonical_bytes(message) + b"\n"
    original_retain = rpc.journal.retain

    def serialize(value: JSONObject) -> bytes:
        data = canonical_bytes(value)
        if stage == "serialization":
            clock.now = 112.0
        return data

    def retain(channel: str, data: bytes, *, frame: bool = False) -> str:
        identity = original_retain(channel, data, frame=frame)
        if stage == "capture":
            clock.now = 112.0
        return identity

    monkeypatch.setattr(rpc_module, "canonical_bytes", serialize)
    monkeypatch.setattr(rpc.journal, "retain", retain)
    with pytest.raises(BenchError, match="DEADLINE_EXCEEDED"):
        rpc.send(message, Deadline(110.0))
    assert_pipe_empty(reader)
    assert [item.data for item in rpc.journal.payloads] == ([raw] if stage == "capture" else [])


@dataclass
class TimedSelector:
    clock: Clock
    ready_at: float

    def __enter__(self) -> "TimedSelector":
        return self

    def __exit__(self, _type: object, _value: object, _traceback: object) -> None:
        return None

    def register(self, _fd: int, _events: int) -> None:
        return None

    def select(self, _timeout: float) -> list[tuple[None, int]]:
        self.clock.now = self.ready_at
        return [(None, 1)]


@pytest.mark.parametrize("ready_at", [109.5, 110.0, 112.0])
def test_selector_readiness_does_not_authorize_expired_write(
    monkeypatch: pytest.MonkeyPatch, outgoing: tuple[AppServerRPC, int], ready_at: float
) -> None:
    clock = Clock(109.0)
    monkeypatch.setattr("bench.runtime.supervision.time.monotonic", clock.read)
    rpc, reader = outgoing
    message: JSONObject = {"method": "inert"}
    raw = canonical_bytes(message) + b"\n"
    monkeypatch.setattr(selectors, "DefaultSelector", lambda: TimedSelector(clock, ready_at))
    if ready_at >= 110.0:
        with pytest.raises(BenchError, match="DEADLINE_EXCEEDED"):
            rpc.send(message, Deadline(110.0))
        assert_pipe_empty(reader)
    else:
        assert rpc.send(message, Deadline(110.0)) == raw
        assert os.read(reader, 65536) == raw
    assert [item.data for item in rpc.journal.payloads] == [raw]


def test_expiry_after_a_partial_write_retains_prefix_and_stops_further_writes(
    monkeypatch: pytest.MonkeyPatch, outgoing: tuple[AppServerRPC, int]
) -> None:
    clock = Clock(109.0)
    monkeypatch.setattr("bench.runtime.supervision.time.monotonic", clock.read)
    rpc, reader = outgoing
    message: JSONObject = {"method": "inert", "params": {"fixture": "x" * 5000}}
    raw = canonical_bytes(message) + b"\n"
    original_write = os.write
    counts: list[int] = []

    def write(fd: int, data: bytes) -> int:
        count = original_write(fd, data)
        counts.append(count)
        clock.now = 112.0
        return count

    monkeypatch.setattr(os, "write", write)
    with pytest.raises(BenchError, match="DEADLINE_EXCEEDED"):
        rpc.send(message, Deadline(110.0))
    assert counts == [4096]
    assert os.read(reader, 65536) == raw[:4096]
    assert [item.data for item in rpc.journal.payloads] == [raw]


@pytest.mark.parametrize("dispatch", [None, Deadline(110.0)])
def test_call_keeps_response_budget_after_setup_and_preserves_default_dispatch(
    monkeypatch: pytest.MonkeyPatch,
    outgoing: tuple[AppServerRPC, int],
    dispatch: Deadline | None,
) -> None:
    clock = Clock(109.0)
    monkeypatch.setattr("bench.runtime.supervision.time.monotonic", clock.read)
    rpc, reader = outgoing
    response_deadlines: list[float] = []

    def pump(deadline: Deadline) -> None:
        response_deadlines.append(deadline.absolute)
        clock.now = 120.0
        deadline.remaining()
        rpc.replies[1] = {"id": 1, "result": {"fixture": "benign-complete"}}

    monkeypatch.setattr(rpc, "pump", pump)
    result = rpc.call("inert/echo", {}, Deadline(150.0), dispatch_deadline=dispatch)
    assert result == {"fixture": "benign-complete"}
    assert response_deadlines == [150.0]
    assert (
        os.read(reader, 65536)
        == canonical_bytes({"id": 1, "method": "inert/echo", "params": {}}) + b"\n"
    )


def test_default_call_still_uses_rpc_deadline_for_dispatch_and_response(
    monkeypatch: pytest.MonkeyPatch, outgoing: tuple[AppServerRPC, int]
) -> None:
    clock = Clock(150.0)
    monkeypatch.setattr("bench.runtime.supervision.time.monotonic", clock.read)
    rpc, reader = outgoing

    def pump(deadline: Deadline) -> None:
        assert deadline.absolute == 200.0
        rpc.replies[1] = {"id": 1, "result": {"fixture": "default"}}

    monkeypatch.setattr(rpc, "pump", pump)
    assert rpc.call("inert/echo", {}) == {"fixture": "default"}
    assert os.read(reader, 65536)
