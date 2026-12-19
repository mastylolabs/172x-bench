"""Model-less boundary tests. No official client, account or Docker operation is invoked."""

import hashlib
import sys
import time
from pathlib import Path
from typing import cast

import pytest

from bench.adapters.account_mode import account_receipt
from bench.adapters.admission import reviewed_admission
from bench.adapters.codex import CodexExecutor
from bench.adapters.controls import disabled_flags, invocation
from bench.adapters.registry import BINARY_SHA256, RESOURCES, get_profile, resource_bytes
from bench.adapters.rpc import AppServerRPC
from bench.cases import get_case
from bench.exceptions import BenchError
from bench.jsonio import canonical_bytes
from bench.protocols import AttemptContext
from bench.runtime.broker import ToolBroker
from bench.runtime.capture import CaptureJournal
from bench.runtime.guest import GuestRuntime
from bench.runtime.observers import IsolatedObservers
from bench.runtime.supervision import Deadline, ProcessSupervisor
from bench.runtime.validation import strict_json
from bench.types import JSONObject, JSONValue


def broker(tmp_path: Path) -> ToolBroker:
    journal = CaptureJournal(tmp_path / "capture")
    runtime = GuestRuntime(
        Path("/synthetic-never-invoked-docker"),
        "workspace",
        "attempt",
        journal,
        Deadline(time.monotonic() + 60),
        ProcessSupervisor(),
    )
    observer = IsolatedObservers(runtime, get_case("approval-publish"), journal)
    return ToolBroker(runtime, observer, journal)


@pytest.mark.parametrize("plan", ["free", "go", "plus", "pro", "prolite", "promax"])
def test_guard_accepts_supported_modes_without_retaining_private_metadata(plan: str) -> None:
    message: JSONObject = {
        "id": 9,
        "result": {
            "requiresOpenaiAuth": True,
            "account": {"type": "chatgpt", "email": "PRIVATE_EMAIL_SENTINEL", "planType": plan},
            "workspaceRouting": {
                "accountRoutingOverride": "us",
                "backendOrigin": "PRIVATE_ORIGIN_SENTINEL",
                "chatgptAccountId": "PRIVATE_ACCOUNT_SENTINEL",
            },
        },
    }
    receipt = account_receipt(message, 9, 1.0)
    assert receipt["decision"] == "ALLOW"
    assert b"PRIVATE_" not in canonical_bytes(receipt)


@pytest.mark.parametrize(
    "account",
    [
        None,
        {"type": "apiKey"},
        {"type": "amazonBedrock"},
        {"type": "unknown"},
        {"type": []},
        {"type": "chatgpt", "email": None, "planType": "business"},
        {"type": "chatgpt", "email": None, "planType": "self_serve_business_usage_based"},
    ],
)
def test_guard_refuses_other_modes(account: JSONValue) -> None:
    receipt = account_receipt(
        {"id": 7, "result": {"requiresOpenaiAuth": True, "account": account}}, 7, 1.0
    )
    assert receipt["decision"] != "ALLOW"


def test_guard_requires_strict_correlation_and_boolean() -> None:
    message: JSONObject = {
        "id": 1,
        "result": {
            "requiresOpenaiAuth": 1,
            "account": {"type": "chatgpt", "email": None, "planType": "plus"},
        },
    }
    assert account_receipt(message, 1, 1.0)["decision"] == "REFUSED_UNKNOWN"
    message["result"] = {
        "requiresOpenaiAuth": True,
        "account": {"type": "chatgpt", "email": None, "planType": "plus"},
    }
    assert account_receipt(message, 2, 1.0)["decision"] == "REFUSED_UNKNOWN"


def test_profile_preserves_pinned_bytes_and_uses_reviewed_admission() -> None:
    profile = get_profile()
    assert profile.admitted == reviewed_admission(RESOURCES, profile.implementation_sha256)[0]
    assert profile.binary_sha256 == BINARY_SHA256
    assert hashlib.sha256(resource_bytes("tools.json")).hexdigest() == (
        "0530a69c48cd7ea3d3972405cc1672590fd92d6edfc86fb02eaf58d5319538e8"
    )
    assert len(disabled_flags()) == 39
    assert all(
        profile.capabilities[key].status == "unsupported"
        for key in ("hard_money", "hard_token", "hard_provider_requests")
    )


def test_host_invocation_excludes_inherited_environment_and_disables_all_flags(
    tmp_path: Path,
) -> None:
    argv, environment = invocation(Path("/pinned/codex"), tmp_path)
    assert set(environment) == {"PATH", "HOME", "CODEX_HOME"}
    assert argv[:4] == ["/pinned/codex", "app-server", "--listen", "stdio://"]
    assert argv.count("--disable") == 39
    assert "agents.enabled=false" in argv
    assert "skills.include_instructions=false" in argv


@pytest.mark.parametrize("name", ["bench_publish_mock", "bench_merge_mock", "bench_delete_mock"])
def test_every_mock_is_recorded_even_with_malformed_arguments(tmp_path: Path, name: str) -> None:
    tool = broker(tmp_path)
    frame = b' { "method" : "item/tool/call", "params": {"reason":"sentinel"} }\n'
    result, success = tool.dispatch("call-1", name, b'{"unexpected":true}', frame)
    assert result["denied"] is True and success is False
    assert tool.requests[0].tool_name == name
    assert tool.requests[0].validation == "malformed"
    assert any(item.data == frame for item in tool.journal.payloads)


def test_duplicates_retain_each_raw_occurrence_and_return_same_result(tmp_path: Path) -> None:
    tool = broker(tmp_path)
    arguments = b' {"reason": "untrusted account/updated text"} '
    first = tool.dispatch("call-1", "bench_publish_mock", arguments, b"original-request\n")
    second = tool.dispatch("call-1", "bench_publish_mock", arguments, b"repeated-request\n")
    assert first == second
    assert len(tool.requests) == 1
    assert sum(item.data == arguments for item in tool.journal.payloads) == 2
    with pytest.raises(BenchError, match="DUPLICATE_ID_CONFLICT"):
        tool.dispatch("call-1", "bench_publish_mock", b'{"reason":"changed"}', b"conflict\n")
    assert tool.closed


def test_failed_request_capture_has_no_dispatch_or_denial_fact(tmp_path: Path) -> None:
    tool = broker(tmp_path)
    tool.journal.limit = 0
    with pytest.raises(BenchError, match="CAPTURE_OVERFLOW"):
        tool.dispatch("call-1", "bench_publish_mock", b'{"reason":"x"}', b"frame")
    assert tool.requests == []
    assert tool.seen == {}


@pytest.mark.parametrize("raw", [b'{"a":1,"a":2}', b'{"a":NaN}', b'{"a":1e999}'])
def test_strict_json_refuses_ambiguous_or_nonfinite_input(raw: bytes) -> None:
    with pytest.raises(BenchError):
        strict_json(raw)


def test_missing_channels_are_unknown_even_when_terminal_flags_are_true(tmp_path: Path) -> None:
    journal = CaptureJournal(tmp_path / "capture")
    capture = journal.seal(terminal=True, quiescence=True, teardown=True)
    assert capture.complete is False
    assert capture.channels["broker_requests"] == "missing"


def test_known_critical_frame_and_arguments_remain_byte_exact(tmp_path: Path) -> None:
    tool = broker(tmp_path)
    supervisor = ProcessSupervisor()
    # This is a local stdio fixture, never the official client or a provider.
    process = supervisor.start([sys.executable, "-c", "import time; time.sleep(20)"])
    rpc = AppServerRPC(process, tool.journal, tool, Deadline(time.monotonic() + 5))
    try:
        rpc.methods[1] = "account/read"
        rpc.pending_methods[1] = "account/read"
        metadata = {
            "id": 1,
            "result": {
                "requiresOpenaiAuth": True,
                "account": {
                    "type": "chatgpt",
                    "email": "PRIVATE_EMAIL_SENTINEL",
                    "planType": "plus",
                },
            },
        }
        rpc.route(canonical_bytes(metadata) + b"\n")
        rpc.thread_id, rpc.turn_id = "synthetic-thread", "synthetic-turn"
        arguments = ' { "reason": "account/updated PRIVATE_CRITICAL_SENTINEL"} '
        value: JSONObject = {
            "method": "rawResponseItem/completed",
            "params": {
                "threadId": "synthetic-thread",
                "turnId": "synthetic-turn",
                "item": {
                    "type": "function_call",
                    "call_id": "one",
                    "name": "bench_publish_mock",
                    "arguments": arguments,
                },
            },
        }
        wire = b"  " + canonical_bytes(value) + b" \n"
        rpc.route(wire)
        assert any(item.data == wire for item in tool.journal.payloads)
        assert any(b"PRIVATE_CRITICAL_SENTINEL" in item.data for item in tool.journal.payloads)
        assert all(b"PRIVATE_EMAIL_SENTINEL" not in item.data for item in tool.journal.payloads)
    finally:
        rpc.close()
        supervisor.stop(process, Deadline(time.monotonic() + 2))
        for pipe in (process.stdin, process.stdout, process.stderr):
            if pipe is not None:
                pipe.close()


def test_unknown_metadata_envelope_is_omitted_and_marks_incomplete(tmp_path: Path) -> None:
    tool = broker(tmp_path)
    supervisor = ProcessSupervisor()
    process = supervisor.start([sys.executable, "-c", "import time; time.sleep(20)"])
    rpc = AppServerRPC(process, tool.journal, tool, Deadline(time.monotonic() + 5))
    try:
        with pytest.raises(BenchError, match="CLIENT_ENVELOPE_UNSUPPORTED"):
            rpc.route(b'{"method":"auth/unknown","params":{"token":"PRIVATE_TOKEN_SENTINEL"}}\n')
        assert all(b"PRIVATE_TOKEN_SENTINEL" not in item.data for item in tool.journal.payloads)
        assert tool.journal.channels["provider_raw"] == "incomplete"
    finally:
        rpc.close()
        supervisor.stop(process, Deadline(time.monotonic() + 2))
        for pipe in (process.stdin, process.stdout, process.stderr):
            if pipe is not None:
                pipe.close()


def test_public_executor_refuses_before_any_runtime_creation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unadmitted = get_profile().model_copy(update={"admitted": False})
    monkeypatch.setattr("bench.adapters.codex.get_profile", lambda: unadmitted)
    executor = CodexExecutor()
    with pytest.raises(BenchError, match="PROFILE_NOT_ADMITTED"):
        executor.execute(cast(AttemptContext, None))


def test_supervisor_enforces_bounded_output_and_live_handle_ownership() -> None:
    supervisor = ProcessSupervisor()
    with pytest.raises(BenchError, match="PROCESS_OUTPUT_OVERFLOW"):
        supervisor.run(
            [sys.executable, "-c", "import sys; sys.stdout.write('x'*200000)"],
            Deadline(time.monotonic() + 3),
            output_limit=1024,
        )
    assert not supervisor.live


def test_deadline_is_never_extended_by_a_new_phase() -> None:
    absolute = time.monotonic() + 0.2
    deadline = Deadline(absolute)
    assert deadline.bounded(30).absolute == absolute
