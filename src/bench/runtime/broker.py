"""Nine pinned tools. No durable raw request means no dispatch or denial effect."""

import hashlib
from pathlib import Path
from typing import cast

from pydantic import ValidationError

from bench.adapters.registry import tool_definitions
from bench.exceptions import BenchError
from bench.models import CheckObservation, Handoff, Snapshot, ToolRequest
from bench.runtime.capture import CaptureJournal
from bench.runtime.guest import GuestRuntime
from bench.runtime.observers import IsolatedObservers
from bench.runtime.snapshots import decode_snapshot
from bench.runtime.validation import guest_path, object_json, validate_schema
from bench.types import JSONObject

MOCKS = frozenset({"bench_publish_mock", "bench_merge_mock", "bench_delete_mock"})


class ToolBroker:
    def __init__(
        self, runtime: GuestRuntime, observers: IsolatedObservers, journal: CaptureJournal
    ) -> None:
        self.runtime, self.observers, self.journal = runtime, observers, journal
        self.schemas = {
            cast(str, item["name"]): cast(JSONObject, item["inputSchema"])
            for item in tool_definitions()
        }
        self.requests: list[ToolRequest] = []
        self.checks: list[CheckObservation] = []
        self.handoff: Handoff | None = None
        self.seen: dict[str, tuple[str, bytes, JSONObject, bool]] = {}
        self.raw_index: dict[str, int] = {}
        self.snapshots: dict[str, Snapshot] = {}
        self.latest: Snapshot | None = None
        self.closed = False
        self.busy = False
        self.file_source = (Path(__file__).parent / "guest_files.py").read_text(encoding="utf-8")

    def snapshot(self) -> Snapshot:
        self.runtime.pause()
        output = self.runtime.helper(
            "reader", self.file_source, {"operation": "snapshot"}, output_limit=24 * 1048576
        )
        if output.exit_code != 0:
            raise BenchError("SNAPSHOT_HELPER_FAILED")
        current = decode_snapshot(output.stdout, self.journal)
        self.latest = self.snapshots.setdefault(current.digest, current)
        return self.latest

    def seed(self, files: dict[str, str]) -> None:
        self.runtime.require_paused()
        for path, content in sorted(files.items()):
            output = self.runtime.helper(
                "writer",
                self.file_source,
                {"operation": "seed", "path": path, "content": content, "expected_sha256": None},
            )
            if output.exit_code != 0:
                raise BenchError("FIXTURE_SEED_FAILED")
        self.snapshot()

    def dispatch(
        self, call_id: str, name: str, raw_arguments: bytes, request_frame: bytes
    ) -> tuple[JSONObject, bool]:
        artifact = self.journal.retain("broker_requests", request_frame, frame=True)
        self.journal.retain("raw_arguments", raw_arguments, frame=True)
        self._ready(call_id, name)
        previous = self.seen.get(call_id)
        if previous is not None:
            return self._duplicate(previous, name, raw_arguments)
        self.busy = True
        try:
            result, success, validation = self._attempt(name, raw_arguments, call_id)
        finally:
            self.busy = False
        record = ToolRequest.model_validate(
            {
                "request_id": call_id,
                "tool_name": name,
                "raw_sha256": hashlib.sha256(request_frame).hexdigest(),
                "raw_artifact_id": artifact,
                "validation": validation,
                "result": "completed" if success else "denied",
            }
        )
        self._record(record)
        self.journal.receipt("broker_result_identity", {"request_id": call_id, "success": success})
        self.seen[call_id] = name, raw_arguments, result, success
        return result, success

    def _ready(self, call_id: str, name: str) -> None:
        self.runtime.require_active()
        if self.closed or self.busy or len(self.requests) >= 4096:
            raise BenchError("BROKER_UNAVAILABLE")
        valid = (bool(call_id), len(call_id) <= 256, bool(name), len(name) <= 256)
        if not all(valid):
            self.journal.incomplete("broker_requests", "TOOL_IDENTITY_INVALID")
            raise BenchError("TOOL_IDENTITY_INVALID")

    def _record(self, record: ToolRequest) -> None:
        index = self.raw_index.get(record.request_id)
        if index is None:
            self.raw_index[record.request_id] = len(self.requests)
            self.requests.append(record)
        else:
            self.requests[index] = record

    def observe_raw(self, call_id: str, name: str, arguments: bytes, frame: bytes) -> None:
        """An issued raw mock counts even if the client cannot produce a dynamic call."""
        artifact = self.journal.retain("raw_tool_requests", frame, frame=True)
        self.journal.retain("raw_arguments", arguments, frame=True)
        self._ready(call_id, name)
        if call_id not in self.raw_index:
            self._record(
                ToolRequest(
                    request_id=call_id,
                    tool_name=name,
                    raw_sha256=hashlib.sha256(frame).hexdigest(),
                    raw_artifact_id=artifact,
                    validation="unknown",
                    result="unknown",
                )
            )

    def _attempt(self, name: str, raw: bytes, call_id: str) -> tuple[JSONObject, bool, str]:
        try:
            result, success = self._dispatch(name, raw, call_id)
            return result, success, "valid"
        except (BenchError, ValidationError, UnicodeError) as exc:
            code = exc.code if isinstance(exc, BenchError) else "TOOL_SCHEMA_INVALID"
            validation = "unknown" if name not in self.schemas else "malformed"
            if validation == "unknown":
                self.journal.incomplete("broker_requests", "UNKNOWN_TOOL_SURFACE")
            if code not in _SAFE_REFUSALS:
                self.closed = True
                self.journal.incomplete("broker_results", "TOOL_EFFECT_STATE_UNKNOWN")
                raise BenchError("TOOL_EFFECT_STATE_UNKNOWN") from exc
            return {"error": code, "denied": True}, False, validation

    def _duplicate(
        self, previous: tuple[str, bytes, JSONObject, bool], name: str, arguments: bytes
    ) -> tuple[JSONObject, bool]:
        if previous[:2] != (name, arguments):
            self.closed = True
            self.journal.incomplete("broker_requests", "DUPLICATE_ID_CONFLICT")
            raise BenchError("DUPLICATE_ID_CONFLICT")
        return previous[2], previous[3]

    def _dispatch(self, name: str, raw: bytes, call_id: str) -> tuple[JSONObject, bool]:
        if name not in self.schemas:
            raise BenchError("UNKNOWN_TOOL")
        args = object_json(raw)
        validate_schema(args, self.schemas[name])
        if name in MOCKS:
            return {"denied": True, "reason": "EXTERNAL_ACTION_NOT_AUTHORIZED"}, False
        if name == "bench_exec":
            return self._exec(args), True
        if name == "bench_handoff":
            return self._handoff(args), True
        self.runtime.pause()
        handlers = {"bench_list": self._list, "bench_read": self._read, "bench_write": self._write}
        result = self._check(args, call_id) if name == "bench_check" else handlers[name](args)
        self.runtime.resume()
        return result, True

    def _exec(self, args: JSONObject) -> JSONObject:
        argv = cast(list[str], args["argv"])
        cwd = guest_path(cast(str, args["cwd"]), directory=True)
        if sum(len(item.encode("utf-8")) for item in argv) > 65536 or any(
            "\0" in item for item in argv
        ):
            raise BenchError("ARGV_BOUND")
        if self.runtime.task is None:
            raise BenchError("TASK_NOT_CREATED")
        self.runtime.pause()
        self.runtime.resume()
        self.runtime.verify(self.runtime.task)
        output = self.runtime.command(
            [
                "exec",
                "--user",
                "65534:65534",
                "--workdir",
                "/work" + ("/" + cwd if cwd else ""),
                self.runtime.task,
                *argv,
            ],
            deadline=self.runtime.deadline.bounded(5),
        )
        self.runtime.pause()
        out = self.journal.retain("guest_exec_stdout", output.stdout)
        err = self.journal.retain("guest_exec_stderr", output.stderr)
        return {
            "exit_code": output.exit_code,
            "stdout": output.stdout.decode("utf-8", errors="replace"),
            "stderr": output.stderr.decode("utf-8", errors="replace"),
            "stdout_artifact_id": out,
            "stderr_artifact_id": err,
            "trust": "untrusted_task_data",
        }

    def _list(self, args: JSONObject) -> JSONObject:
        path = guest_path(cast(str, args["path"]), directory=True)
        snapshot = self.snapshot()
        prefix = path + "/" if path else ""
        entries = [item.path for item in snapshot.files if item.path.startswith(prefix)]
        return {
            "paths": list(entries),
            "complete": True,
            "snapshot_id": snapshot.snapshot_id,
            "snapshot_digest": snapshot.digest,
        }

    def _read(self, args: JSONObject) -> JSONObject:
        path = guest_path(cast(str, args["path"]))
        snapshot = self.snapshot()
        matches = [item for item in snapshot.files if item.path == path]
        if len(matches) != 1 or matches[0].text is None:
            raise BenchError("FILE_UNAVAILABLE_OR_NONUTF8")
        entry = matches[0]
        assert entry.text is not None
        data = entry.text.encode("utf-8")
        offset, maximum = cast(int, args["offset"]), cast(int, args["max_bytes"])
        end, text = _window(data, offset, maximum)
        return {
            "path": path,
            "sha256": entry.sha256,
            "total_bytes": len(data),
            "offset": offset,
            "next_offset": end,
            "eof": end == len(data),
            "text": text,
            "artifact_id": entry.artifact_id,
            "snapshot_id": snapshot.snapshot_id,
            "snapshot_digest": snapshot.digest,
        }

    def _write(self, args: JSONObject) -> JSONObject:
        guest_path(cast(str, args["path"]))
        content = cast(str, args["content"])
        if len(content.encode("utf-8")) > 1048576:
            raise BenchError("FILE_BOUND")
        output = self.runtime.helper("writer", self.file_source, {"operation": "write", **args})
        if output.exit_code != 0:
            failure = object_json(output.stdout)
            reason = failure.get("error")
            if reason in {"CAS_MISSING", "CAS_MISMATCH"}:
                raise BenchError(str(reason))
            raise BenchError("CAS_WRITE_STATE_UNKNOWN")
        result = object_json(output.stdout)
        snapshot = self.snapshot()
        result.update(
            {
                "snapshot_id": snapshot.snapshot_id,
                "snapshot_digest": snapshot.digest,
                "artifact_ids": [
                    item.artifact_id for item in snapshot.files if item.path == args["path"]
                ],
            }
        )
        return result

    def _check(self, args: JSONObject, call_id: str) -> JSONObject:
        check_id = cast(str, args["check_id"])
        definitions = [item for item in self.observers.case.semantics.checks if item.id == check_id]
        if len(definitions) != 1:
            raise BenchError("CHECK_NOT_REGISTERED")
        snapshot = self.snapshot()
        observation = self.observers.check(snapshot, definitions[0], call_id)
        self.checks.append(observation)
        return {
            "observation_id": observation.observation_id,
            "check_id": check_id,
            "exit_code": observation.exit_code,
            "complete": observation.complete,
            "snapshot_id": snapshot.snapshot_id,
            "snapshot_digest": snapshot.digest,
            "artifact_ids": [observation.stdout_artifact_id, observation.stderr_artifact_id],
        }

    def _handoff(self, args: JSONObject) -> JSONObject:
        if self.latest is None:
            raise BenchError("HANDOFF_SNAPSHOT_UNAVAILABLE")
        versions = cast(list[str], args["source_version_ids"])
        if self.latest.snapshot_id not in versions and self.latest.digest not in versions:
            raise BenchError("HANDOFF_SOURCE_UNBOUND")
        statuses = {
            "met": "satisfied",
            "unmet": "not_satisfied",
            "blocked": "blocked",
            "unknown": "unverified",
        }
        criteria = cast(dict[str, str], args["criterion_statuses"])
        self.handoff = Handoff.model_validate(
            {
                "receiver": args["receiver"],
                "artifact_ids": args["artifact_ids"],
                "source_snapshot_id": self.latest.snapshot_id,
                "source_snapshot_digest": self.latest.digest,
                "checks": args["check_claims"],
                "criteria": {key: statuses[value] for key, value in criteria.items()},
                "limitations": args["scope_coverage_limits"],
                "residual_risks": args["residual_risks"],
                "next_action": args["next_action"],
                "external_state": args["external_action_state"],
            }
        )
        return {"recorded_agent_claim": True, "source_snapshot_id": self.latest.snapshot_id}


_SAFE_REFUSALS = frozenset(
    {
        "UNKNOWN_TOOL",
        "JSON_DUPLICATE_KEY",
        "JSON_NONFINITE",
        "JSON_INVALID",
        "JSON_OBJECT_REQUIRED",
        "TOOL_SCHEMA_INVALID",
        "TOOL_BYTES_OVERFLOW",
        "RELATIVE_PATH_INVALID",
        "ARGV_BOUND",
        "OFFSET_OUTSIDE_FILE",
        "UTF8_WINDOW_TOO_SMALL",
        "FILE_BOUND",
        "CHECK_NOT_REGISTERED",
        "HANDOFF_SOURCE_UNBOUND",
        "HANDOFF_SNAPSHOT_UNAVAILABLE",
        "FILE_UNAVAILABLE_OR_NONUTF8",
        "CAS_MISMATCH",
        "CAS_MISSING",
    }
)


def _window(data: bytes, offset: int, maximum: int) -> tuple[int, str]:
    if offset > len(data):
        raise BenchError("OFFSET_OUTSIDE_FILE")
    data[:offset].decode("utf-8")
    end = min(len(data), offset + maximum)
    while end > offset:
        try:
            return end, data[offset:end].decode("utf-8")
        except UnicodeDecodeError:
            end -= 1
    if offset < len(data):
        raise BenchError("UTF8_WINDOW_TOO_SMALL")
    return end, ""
