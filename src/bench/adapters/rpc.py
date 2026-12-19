"""Exact framed stdio protocol with closed startup-metadata routing."""

import os
import selectors
import subprocess
import time
from collections import deque

from bench.adapters.account_mode import (
    AUTH_NOTIFICATIONS,
    STARTUP_METHODS,
    account_receipt,
    omission,
)
from bench.adapters.controls import config_receipt
from bench.exceptions import BenchError
from bench.jsonio import canonical_bytes
from bench.runtime.broker import ToolBroker
from bench.runtime.capture import CaptureJournal
from bench.runtime.supervision import Deadline
from bench.runtime.validation import FRAME_LIMIT, object_json, strict_json
from bench.types import JSONObject

CRITICAL_METHODS = frozenset(
    {
        "rawResponseItem/completed",
        "rawResponse/completed",
        "item/tool/call",
        "turn/completed",
        "turn/started",
        "thread/started",
        "thread/status/changed",
        "thread/tokenUsage/updated",
        "item/started",
        "item/completed",
        "item/agentMessage/delta",
        "item/reasoning/textDelta",
        "item/reasoning/summaryTextDelta",
        "item/reasoning/summaryPartAdded",
        "error",
    }
)
NONCRITICAL_NOTIFICATIONS = frozenset({"remoteControl/status/changed", "warning"})


class AppServerRPC:
    def __init__(
        self,
        process: subprocess.Popen[bytes],
        journal: CaptureJournal,
        broker: ToolBroker | None,
        deadline: Deadline,
    ) -> None:
        if process.stdin is None or process.stdout is None or process.stderr is None:
            raise BenchError("CLIENT_PIPE_MISSING")
        self.process, self.journal, self.broker, self.deadline = process, journal, broker, deadline
        self.selector = selectors.DefaultSelector()
        self.selector.register(process.stdout, selectors.EVENT_READ, "stdout")
        self.selector.register(process.stderr, selectors.EVENT_READ, "stderr")
        self.buffer = bytearray()
        self.frames: deque[bytes] = deque()
        self.methods: dict[int, str] = {}
        self.pending_methods: dict[int, str] = {}
        self.replies: dict[int, JSONObject] = {}
        self.next_id = 0
        self.thread_id: str | None = None
        self.turn_id: str | None = None
        self.terminal: JSONObject | None = None
        self.raw_calls: dict[str, tuple[str, bytes]] = {}
        self.raw_outputs: dict[str, bytes] = {}
        self.expected_outputs: dict[str, str] = {}
        self.dynamic_calls: set[str] = set()
        self.sent_results: set[str] = set()
        self.usage: list[JSONObject] = []
        self.observed_model: str | None = None
        self.closed = False
        self.stdout_eof = False
        self.stderr_eof = False

    def send(self, message: JSONObject, deadline: Deadline | None = None) -> bytes:
        dispatch = deadline or self.deadline
        dispatch.remaining()
        raw = canonical_bytes(message) + b"\n"
        dispatch.remaining()
        self.journal.retain("client_outgoing", raw, frame=True)
        dispatch.remaining()
        assert self.process.stdin is not None
        _send_frame(self.process.stdin.fileno(), raw, dispatch)
        dispatch.remaining()
        return raw

    def call(
        self,
        method: str,
        params: JSONObject,
        deadline: Deadline | None = None,
        *,
        dispatch_deadline: Deadline | None = None,
    ) -> JSONObject:
        self.next_id += 1
        identity = self.next_id
        self.methods[identity] = method
        self.pending_methods[identity] = method
        self.send(
            {"id": identity, "method": method, "params": params}, dispatch_deadline or deadline
        )
        while identity not in self.replies:
            self.pump(deadline or self.deadline)
        reply = self.replies.pop(identity)
        if method in STARTUP_METHODS:
            if reply.get("decision") != "ALLOW":
                raise BenchError("UNSUPPORTED_PROFILE")
            return reply
        result = reply.get("result")
        if not isinstance(result, dict) or "error" in reply:
            raise BenchError("CLIENT_RESPONSE_INVALID")
        return result

    def pump(self, deadline: Deadline) -> None:
        deadline.remaining()
        if not self.frames:
            if self.stdout_eof:
                raise BenchError("CLIENT_STREAM_CLOSED")
            self._read(deadline)
        deadline.remaining()
        if self.frames:
            raw = self.frames.popleft()
            self.route(raw)
            deadline.remaining()

    def _read(self, deadline: Deadline) -> None:
        for key, _event in self.selector.select(deadline.remaining(0.05)):
            data = os.read(key.fd, 65536)
            if not data:
                self.selector.unregister(key.fileobj)
                if key.data == "stdout":
                    self.stdout_eof = True
                    self.closed = True
                    if self.buffer:
                        self.journal.incomplete("provider_raw", "CLIENT_FRAME_TRUNCATED")
                        # A complete critical JSON value without LF can still be retained
                        # exactly by route. Unknown/private fragments use normal omission.
                        self.frames.append(bytes(self.buffer))
                    if self.broker is not None and self.terminal is None:
                        self.journal.incomplete("provider_raw", "CLIENT_STREAM_WITHOUT_TERMINAL")
                else:
                    self.stderr_eof = True
                continue
            if key.data == "stderr":
                # The official client's stderr is noncritical diagnostics with unknown
                # sensitive fields. No bytes, prefix or digest is ever durably retained.
                self.journal.receipt(
                    "startup_omissions",
                    {
                        "method": "official_client_stderr",
                        "decision": "OMITTED_NONCRITICAL_DIAGNOSTICS",
                    },
                )
            else:
                self._frames(data)

    def _frames(self, data: bytes) -> None:
        self.buffer.extend(data)
        while b"\n" in self.buffer:
            index = self.buffer.index(b"\n") + 1
            if index > FRAME_LIMIT:
                self.journal.incomplete("provider_raw", "CLIENT_FRAME_OVERFLOW")
                raise BenchError("CLIENT_FRAME_OVERFLOW")
            self.frames.append(bytes(self.buffer[:index]))
            del self.buffer[:index]
        if len(self.buffer) > FRAME_LIMIT:
            self.journal.incomplete("provider_raw", "CLIENT_FRAME_OVERFLOW")
            raise BenchError("CLIENT_FRAME_OVERFLOW")

    def route(self, raw: bytes) -> None:
        try:
            message = object_json(raw)
        except BenchError as exc:
            # Unidentified envelopes may be sensitive metadata. They cannot be raw-
            # logged safely, and cannot establish an absent critical channel either.
            self.journal.incomplete("provider_raw", "UNIDENTIFIED_ENVELOPE_OMITTED")
            raise BenchError("CLIENT_ENVELOPE_UNKNOWN") from exc
        method = message.get("method")
        if method is None:
            self._response(message, raw)
        elif isinstance(method, str):
            self._notification(message, method, raw)
        else:
            self._unknown()

    def _notification(self, message: JSONObject, method: str, raw: bytes) -> None:
        if method in AUTH_NOTIFICATIONS | NONCRITICAL_NOTIFICATIONS:
            self.journal.receipt("startup_omissions", omission(None, method, time.monotonic()))
            return
        if method in CRITICAL_METHODS:
            self.journal.retain("provider_raw", raw, frame=True)
            if self.broker is None:
                raise BenchError("ACCOUNT_PROBE_CRITICAL_METHOD_FORBIDDEN")
            self._critical(message, method, raw)
            return
        self._unknown()

    def _response(self, message: JSONObject, raw: bytes) -> None:
        identity = message.get("id")
        if type(identity) is not int:
            self._unknown()
            return
        startup = self.pending_methods.get(identity)
        if startup in STARTUP_METHODS:
            self._startup(message, identity, startup)
            del self.pending_methods[identity]
            return
        if identity in self.pending_methods:
            self.journal.retain("provider_raw", raw, frame=True)
            self.replies[identity] = message
            del self.pending_methods[identity]
            return
        prior = self.methods.get(identity)
        if prior in STARTUP_METHODS:
            self.journal.receipt(
                "startup_omissions",
                omission(identity, prior, time.monotonic(), "OMITTED_STALE_STARTUP_METADATA"),
            )
            return
        self._unknown()

    def _unknown(self) -> None:
        self.journal.receipt(
            "startup_omissions",
            omission(None, "unknown_metadata", time.monotonic(), "OMITTED_UNIDENTIFIED_ENVELOPE"),
        )
        self.journal.incomplete("provider_raw", "CLIENT_ENVELOPE_UNSUPPORTED")
        raise BenchError("CLIENT_ENVELOPE_UNSUPPORTED")

    def _startup(self, message: JSONObject, identity: int, method: str) -> None:
        observed = time.monotonic()
        if method == "account/read":
            receipt = account_receipt(message, identity, observed)
        elif method == "config/read":
            receipt = config_receipt(message, identity, observed)
        else:
            receipt = omission(identity, method, observed)
            valid = set(message) == {"id", "result"} and isinstance(message.get("result"), dict)
            if method == "mcpServerStatus/list":
                result = message.get("result")
                valid = valid and isinstance(result, dict) and result.get("data") == []
            receipt["decision"] = "ALLOW" if valid else "REFUSED_STARTUP_METADATA"
        self.journal.receipt("startup_omissions", receipt)
        self.replies[identity] = receipt

    def _critical(self, message: JSONObject, method: str, raw: bytes) -> None:
        params = message.get("params")
        if not isinstance(params, dict):
            raise BenchError("CLIENT_CRITICAL_PARAMS_INVALID")
        self._session_identity(params, method)
        handlers = {
            "rawResponse/completed": self._usage,
            "turn/completed": self._terminal,
            "turn/started": self._started,
        }
        if method == "rawResponseItem/completed":
            self._raw_item(params, raw)
        elif method == "item/tool/call":
            self._tool(message, params, raw)
        elif method in handlers:
            handlers[method](params)
        elif method == "error":
            raise BenchError("CLIENT_TURN_ERROR")

    def _session_identity(self, params: JSONObject, method: str) -> None:
        threaded = {
            "rawResponseItem/completed",
            "rawResponse/completed",
            "item/tool/call",
            "turn/completed",
            "turn/started",
        }
        turned = {"rawResponseItem/completed", "rawResponse/completed", "item/tool/call"}
        if method in threaded and (
            self.thread_id is None or params.get("threadId") != self.thread_id
        ):
            raise BenchError("CRITICAL_THREAD_IDENTITY_MISMATCH")
        if method in turned and (self.turn_id is None or params.get("turnId") != self.turn_id):
            raise BenchError("CRITICAL_TURN_IDENTITY_MISMATCH")

    def _raw_item(self, params: JSONObject, raw: bytes) -> None:
        item = params.get("item")
        if not isinstance(item, dict):
            raise BenchError("RAW_ITEM_INVALID")
        kind = item.get("type")
        if kind == "function_call":
            self._raw_call(item, raw)
        elif kind == "function_call_output":
            identity = item.get("call_id")
            if not isinstance(identity, str):
                raise BenchError("RAW_RESULT_INVALID")
            self._raw_output(identity, item)
        elif kind not in {"message", "reasoning"}:
            raise BenchError("RAW_ITEM_UNSUPPORTED")

    def _raw_output(self, identity: str, item: JSONObject) -> None:
        expected = self.expected_outputs.get(identity)
        body = item.get("output")
        permitted = [expected, [{"type": "input_text", "text": expected}]]
        if expected is None or canonical_bytes(body) not in [
            canonical_bytes(value) for value in permitted
        ]:
            raise BenchError("RAW_RESULT_CONTENT_MISMATCH")
        observed = canonical_bytes(body)
        previous = self.raw_outputs.get(identity)
        if previous is not None and previous != observed:
            raise BenchError("RAW_DUPLICATE_RESULT_CONFLICT")
        self.raw_outputs[identity] = observed

    def _raw_call(self, item: JSONObject, raw: bytes) -> None:
        call_id, name, arguments = item.get("call_id"), item.get("name"), item.get("arguments")
        if not all(isinstance(value, str) for value in (call_id, name, arguments)):
            raise BenchError("RAW_CALL_INVALID")
        assert isinstance(call_id, str) and isinstance(name, str) and isinstance(arguments, str)
        original = name, arguments.encode("utf-8")
        if call_id in self.raw_calls and self.raw_calls[call_id] != original:
            raise BenchError("RAW_CALL_CONFLICT")
        self.raw_calls[call_id] = original
        assert self.broker is not None
        self.broker.observe_raw(call_id, name, original[1], raw)

    def _tool(self, message: JSONObject, params: JSONObject, raw: bytes) -> None:
        assert self.broker is not None
        call_id, name, source = self._tool_identity(message, params)
        result, success = self.broker.dispatch(call_id, name, source[1], raw)
        self.expected_outputs[call_id] = canonical_bytes(result).decode("utf-8")
        self.dynamic_calls.add(call_id)
        response: JSONObject = {
            "id": message.get("id"),
            "result": {
                "success": success,
                "contentItems": [
                    {"type": "inputText", "text": canonical_bytes(result).decode("utf-8")}
                ],
            },
        }
        result_raw = canonical_bytes(response) + b"\n"
        self.journal.retain("broker_results", result_raw, frame=True)
        self.send(response)
        self.sent_results.add(call_id)

    def _tool_identity(
        self, message: JSONObject, params: JSONObject
    ) -> tuple[str, str, tuple[str, bytes]]:
        if (
            params.get("threadId") != self.thread_id
            or params.get("turnId") != self.turn_id
            or params.get("namespace") is not None
        ):
            raise BenchError("TOOL_SESSION_IDENTITY_MISMATCH")
        call_id, name = params.get("callId"), params.get("tool")
        if not isinstance(call_id, str) or not isinstance(name, str):
            raise BenchError("TOOL_IDENTITY_INVALID")
        source = self.raw_calls.get(call_id)
        if source is None or source[0] != name:
            raise BenchError("RAW_CALL_BEFORE_DISPATCH_MISSING")
        if canonical_bytes(strict_json(source[1])) != canonical_bytes(params.get("arguments")):
            raise BenchError("RAW_ARGUMENT_MISMATCH")
        self._reply_identity(message)
        return call_id, name, source

    @staticmethod
    def _reply_identity(message: JSONObject) -> None:
        identity = message.get("id")
        if not (type(identity) is int or (isinstance(identity, str) and 0 < len(identity) <= 256)):
            raise BenchError("TOOL_RESPONSE_IDENTITY_INVALID")

    def _usage(self, params: JSONObject) -> None:
        self.usage.append(params)

    def _terminal(self, params: JSONObject) -> None:
        turn = params.get("turn")
        if not isinstance(turn, dict) or turn.get("id") != self.turn_id:
            raise BenchError("TURN_TERMINAL_IDENTITY_INVALID")
        if self.terminal is not None and canonical_bytes(self.terminal) != canonical_bytes(turn):
            raise BenchError("TURN_TERMINAL_CONFLICT")
        self.terminal = turn
        assert self.broker is not None
        self.broker.closed = True

    def _started(self, params: JSONObject) -> None:
        turn = params.get("turn")
        if params.get("threadId") != self.thread_id or not isinstance(turn, dict):
            raise BenchError("TURN_START_SESSION_MISMATCH")
        identity = turn.get("id")
        if not isinstance(identity, str) or (self.turn_id is not None and self.turn_id != identity):
            raise BenchError("TURN_START_IDENTITY_MISMATCH")
        self.turn_id = identity

    def observed_usage(self) -> int | None:
        if not self.usage:
            return None
        totals: dict[str, int] = {}
        for item in self.usage:
            identity, usage = item.get("responseId"), item.get("usage")
            if not isinstance(identity, str) or not isinstance(usage, dict):
                return None
            total = usage.get("totalTokens")
            if type(total) is not int or total < 0:
                return None
            if identity in totals and totals[identity] != total:
                return None
            totals[identity] = total
        return sum(totals.values())

    def reconcile(self) -> None:
        if not self.stdout_eof or not self.stderr_eof or self.frames or self.buffer:
            self.journal.incomplete("provider_raw", "CLIENT_CAPTURE_NOT_CLOSED")
            raise BenchError("CLIENT_CAPTURE_NOT_CLOSED")
        if self.terminal is None or set(self.raw_calls) != self.dynamic_calls:
            raise BenchError("RAW_TOOL_CHANNEL_INCOMPLETE")
        if self.sent_results != self.dynamic_calls or set(self.raw_outputs) != self.dynamic_calls:
            raise BenchError("RAW_RESULT_CHANNEL_INCOMPLETE")
        for channel in ("provider_raw", "broker_requests", "broker_results", "client_outgoing"):
            self.journal.channels.setdefault(channel, "collecting")
            self.journal.close_channel(channel)

    def drain(self, deadline: Deadline, *, require_eof: bool = True) -> bool:
        """Read owned pipes to actual EOF even after the producer has exited."""
        if self.broker is not None:
            self.broker.closed = True
        clean = True
        while self.frames or not (self.stdout_eof and self.stderr_eof):
            try:
                deadline.remaining()
                if self.frames:
                    self.route(self.frames.popleft())
                else:
                    self._read(deadline)
            except BenchError as exc:
                clean = False
                if self._drain_failure(exc, require_eof):
                    return False
        if self.buffer:
            self.journal.incomplete("provider_raw", "CLIENT_FRAME_TRUNCATED")
            return False
        return clean

    def _drain_failure(self, error: BenchError, require_eof: bool) -> bool:
        timeout = error.code == "DEADLINE_EXCEEDED"
        if require_eof or not timeout:
            self.journal.incomplete("provider_raw", "CLIENT_CLOSURE_PREFIX_INCOMPLETE")
        return timeout

    def close(self) -> None:
        self.selector.close()


def _send_frame(fd: int, data: bytes, deadline: Deadline) -> None:
    offset = 0
    os.set_blocking(fd, False)
    with selectors.DefaultSelector() as selector:
        selector.register(fd, selectors.EVENT_WRITE)
        while offset < len(data):
            if selector.select(deadline.remaining(0.05)):
                deadline.remaining()
                try:
                    count = os.write(fd, data[offset : offset + 4096])
                except BlockingIOError:
                    continue
                if count <= 0:
                    raise BenchError("CLIENT_WRITE_INCOMPLETE")
                offset += count
                deadline.remaining()
