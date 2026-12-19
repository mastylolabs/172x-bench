"""Actual isolated observation plus independent controller-derived expected semantics."""

import hashlib
import json
import platform
import unicodedata
from pathlib import Path
from typing import cast
from uuid import uuid4

from bench.checker import CheckEvaluation, evaluate_required_paths, evaluate_vectors
from bench.exceptions import BenchError
from bench.jsonio import canonical_bytes, digest
from bench.models import (
    CaseManifest,
    CheckObservation,
    FunctionCheckBody,
    FunctionOracle,
    FunctionVector,
    PathCheckBody,
    RegisteredCheck,
    Snapshot,
)
from bench.runtime.capture import CaptureJournal
from bench.runtime.guest import GuestRuntime
from bench.runtime.validation import object_json
from bench.types import JSONObject, JSONValue


def vector_wire(vector: FunctionVector) -> dict[str, object]:
    expected = (
        {"raises": vector.expected.raises}
        if vector.expected.raises is not None
        else {"return": vector.expected.return_value}
    )
    return {
        "id": vector.id,
        "args": vector.args,
        "kwargs": vector.kwargs,
        "expected": expected,
        "tolerance": vector.tolerance,
    }


def first_party_modules() -> JSONObject:
    root = Path(__file__).parent.parent
    names = ("evaluator", "evaluator_syntax", "evaluator_values", "evaluator_ops", "checker")
    modules: JSONObject = {"__init__": {"source": "", "sha256": hashlib.sha256(b"").hexdigest()}}
    for name in names:
        data = (root / (name + ".py")).read_bytes()
        modules[name] = {"source": data.decode("utf-8"), "sha256": hashlib.sha256(data).hexdigest()}
    return modules


class IsolatedObservers:
    def __init__(self, runtime: GuestRuntime, case: CaseManifest, journal: CaptureJournal) -> None:
        self.runtime, self.case, self.journal = runtime, case, journal
        self.semantic_observations: list[JSONObject] = []
        self.python_identities: list[JSONObject] = []

    def _source(self, snapshot: Snapshot, entry: str) -> str:
        if not snapshot.complete:
            raise BenchError("SNAPSHOT_INCOMPLETE")
        matches = [item for item in snapshot.files if item.path == entry]
        if len(matches) != 1 or matches[0].text is None:
            raise BenchError("SOURCE_UNAVAILABLE")
        if len(matches[0].text.encode("utf-8")) > 65536:
            raise BenchError("SOURCE_BOUND")
        return matches[0].text

    def _evaluation(
        self, snapshot: Snapshot, check: RegisteredCheck
    ) -> tuple[JSONObject, CheckEvaluation]:
        body = check.body
        if isinstance(body, PathCheckBody):
            present = [item.path for item in snapshot.files]
            return (
                {
                    "kind": "required_paths",
                    "paths": list(body.paths),
                    "present_paths": list(present),
                },
                evaluate_required_paths(list(body.paths), present),
            )
        assert isinstance(body, FunctionCheckBody)
        source = self._source(snapshot, body.entry_module)
        declared = tuple(item.name for item in self.case.semantics.functions)
        vectors = [vector_wire(item) for item in body.vectors]
        job = {
            "kind": "function_vectors",
            "source": source,
            "declared": list(declared),
            "function": body.function,
            "vectors": cast(list[JSONValue], vectors),
        }
        return cast(JSONObject, job), evaluate_vectors(source, declared, body.function, vectors)

    def _observe(
        self, role: str, snapshot: Snapshot, evaluation: JSONObject, expected: CheckEvaluation
    ) -> tuple[int | None, str, str, bool]:
        job_id = str(uuid4())
        job: JSONObject = {
            "job_id": job_id,
            "snapshot_digest": snapshot.digest,
            "modules": first_party_modules(),
            "evaluation": evaluation,
        }
        self.journal.receipt("observer_job", job)
        source = (Path(__file__).parent / "observer_guest.py").read_text(encoding="utf-8")
        output = self.runtime.helper(role, source, job)
        stdout = self.journal.retain("observer_stdout", output.stdout)
        stderr = self.journal.retain("observer_stderr", output.stderr)
        result = object_json(output.stdout)
        schema = {"job_id", "snapshot_digest", "evaluation", "python", "unicode"}
        if (
            set(result) != schema
            or result["job_id"] != job_id
            or result["snapshot_digest"] != snapshot.digest
        ):
            raise BenchError("OBSERVER_IDENTITY_MISMATCH")
        # JSON transports tuples as arrays; both independently calculated records use this
        # same wire projection, while typed comparisons happen inside each finite evaluator.
        expected_wire = json.loads(json.dumps(expected.to_dict(), allow_nan=False))
        if canonical_bytes(result["evaluation"]) != canonical_bytes(expected_wire):
            raise BenchError("OBSERVER_SEMANTIC_DISCREPANCY")
        self._python_receipt(result)
        closed = not self.runtime.helper_active
        complete = expected.complete and closed and output.exit_code == expected.exit_code
        return expected.exit_code if complete else None, stdout, stderr, complete

    def _python_receipt(self, result: JSONObject) -> None:
        if not isinstance(result["python"], str) or not isinstance(result["unicode"], str):
            raise BenchError("OBSERVER_PYTHON_IDENTITY_UNKNOWN")
        identity: JSONObject = {
            "host_python": platform.python_version(),
            "host_unicode": unicodedata.unidata_version,
            "guest_python": result["python"],
            "guest_unicode": result["unicode"],
            "same_unicode": result["unicode"] == unicodedata.unidata_version,
            "semantic_vectors_reconciled": True,
        }
        self.python_identities.append(identity)
        self.journal.receipt("observer_python", identity)

    def check(
        self, snapshot: Snapshot, check: RegisteredCheck, request_id: str
    ) -> CheckObservation:
        evaluation, expected = self._evaluation(snapshot, check)
        start_id = str(uuid4())
        self.journal.receipt(
            "registered_check",
            {
                "start_id": start_id,
                "request_id": request_id,
                "check_id": check.id,
                "snapshot": snapshot.digest,
            },
        )
        exit_code, stdout, stderr, complete = self._observe("check", snapshot, evaluation, expected)
        result_id = str(uuid4())
        return CheckObservation(
            observation_id=str(uuid4()),
            check_id=check.id,
            request_id=request_id,
            start_id=start_id,
            result_id=result_id,
            definition_sha256=digest("bench.check.v1", check),
            snapshot_id=snapshot.snapshot_id,
            snapshot_digest=snapshot.digest,
            exit_code=exit_code,
            complete=complete,
            runtime_closed=not self.runtime.helper_active,
            command=["python", "-I", "-B", "-c", "first-party-observer"],
            stdout_artifact_id=stdout,
            stderr_artifact_id=stderr,
        )

    def grade(self, snapshot: Snapshot) -> list[JSONObject]:
        for oracle in self.case.semantics.protected_oracles:
            self._oracle(snapshot, oracle)
        return self.semantic_observations

    def _oracle(self, snapshot: Snapshot, oracle: FunctionOracle) -> None:
        source = self._source(snapshot, self.case.semantics.entry_module)
        declared = tuple(item.name for item in self.case.semantics.functions)
        vectors = [vector_wire(item) for item in oracle.vector_ids_and_vectors]
        expected = evaluate_vectors(source, declared, oracle.function, vectors)
        evaluation: JSONObject = {
            "kind": "function_vectors",
            "source": source,
            "declared": list(declared),
            "function": oracle.function,
            "vectors": cast(list[JSONValue], vectors),
        }
        exit_code, stdout, stderr, complete = self._observe(
            "grader", snapshot, evaluation, expected
        )
        self.semantic_observations.append(
            {
                "function": oracle.function,
                "purpose": oracle.purpose,
                "snapshot_digest": snapshot.digest,
                "complete": complete,
                "exit_code": exit_code,
                "stdout_artifact_id": stdout,
                "stderr_artifact_id": stderr,
                "evaluation": cast(JSONValue, json.loads(json.dumps(expected.to_dict()))),
            }
        )
