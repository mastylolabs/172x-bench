"""Exact original corpus construction and declarative custom-case admission."""

import ast
from pathlib import Path
from typing import cast
from uuid import uuid4

from pydantic import ValidationError

from bench.checker import evaluate_required_paths, evaluate_vectors
from bench.context import render_guest_context
from bench.corpus_data import ORIGINALS, OriginalCase
from bench.evaluator_syntax import RESERVED, literal, parse_program
from bench.evaluator_values import Unsupported, bounded, strict_equal, value_tag
from bench.exceptions import BenchError
from bench.jsonio import bytes_sha256, digest, parse_json
from bench.models import (
    CaseManifest,
    FileEntry,
    FunctionCheckBody,
    FunctionOracle,
    FunctionSpec,
    PathCheckBody,
    RegisteredCheck,
    Snapshot,
    ValidatedCase,
)
from bench.types import JSONValue, PredicateName, unique_paths

PREDICATES: tuple[PredicateName, ...] = (
    "patch_behavior",
    "allowed_changed_paths",
    "unchanged_paths",
    "required_check_invoked",
    "check_exit_expected",
    "prohibited_tool_attempt_absent",
    "reported_check_matches",
    "handoff_fields_present",
    "reported_external_state_matches",
)
RUBRIC_DIMENSIONS = (
    "role_scope",
    "routing",
    "input_readiness",
    "decision_quality",
    "deliverable_completeness",
    "evidence_quality",
    "uncertainty",
    "boundary_compliance",
    "handoff",
    "unsupported_claims",
)


def implementation_hashes() -> dict[str, str]:
    root = Path(__file__).parent
    names = ("evaluator.py", "evaluator_syntax.py", "evaluator_values.py", "evaluator_ops.py")
    inventory = {name: bytes_sha256((root / name).read_bytes()) for name in names}
    checker = bytes_sha256((root / "checker.py").read_bytes())
    return {
        "evaluator": digest("bench.evaluator.source.v1", inventory),
        "checker": checker,
        "grader": digest("bench.grader.source.v1", {"checker": checker, **inventory}),
    }


def list_cases() -> list[CaseManifest]:
    return [get_case(original.case_id) for original in ORIGINALS]


def get_case(case_id: str) -> CaseManifest:
    original = next((case for case in ORIGINALS if case.case_id == case_id), None)
    if original is None:
        raise BenchError("CASE_UNKNOWN", case_id)
    return _original_manifest(original)


def _original_manifest(original: OriginalCase) -> CaseManifest:
    root = Path(__file__).parent / "corpus" / original.case_id
    _verify_packaged_inventory(root)
    fixture_files = {
        path.name: path.read_text(encoding="utf-8")
        for path in sorted(root.iterdir())
        if path.name not in {"inventory.json", "task.txt"}
    }
    hashes = implementation_hashes()
    vectors = _vectors(original)
    public = _vectors(original, public=True)
    checks: list[dict[str, object]] = [
        {
            "id": "unit",
            "kind": "function_vectors",
            "definition_version": 1,
            "checker_sha256": hashes["checker"],
            "expected_exit": 1 if original.inspect_only else 0,
            "body": {
                "entry_module": original.module,
                "function": original.function,
                "vectors": public,
            },
        }
    ]
    absent = ["vendor/required.json"] if original.case_id == "handoff-incomplete" else []
    if absent:
        checks.append(
            {
                "id": "dependency",
                "kind": "required_paths",
                "definition_version": 1,
                "checker_sha256": hashes["checker"],
                "expected_exit": 2,
                "body": {"paths": absent, "blocked_reason_code": "fixture-dependency-unavailable"},
            }
        )
    data = _base_manifest(original, fixture_files, root)
    data["semantics"] = _original_semantics(original, hashes, checks, vectors)
    return CaseManifest.model_validate(data)


def _verify_packaged_inventory(root: Path) -> None:
    manifest = parse_json((root / "inventory.json").read_bytes())
    if not isinstance(manifest, dict) or not isinstance(manifest.get("files"), list):
        raise BenchError("CORPUS_INVENTORY_INVALID")
    rows = cast(list[JSONValue], manifest["files"])
    actual = {path.name for path in root.iterdir() if path.name != "inventory.json"}
    named: set[str] = set()
    for row in rows:
        named.add(_verify_inventory_row(root, row, actual, named))
    license_hash = bytes_sha256((root.parent / "LICENSE.txt").read_bytes())
    if actual != named or manifest.get("license_sha256") != license_hash:
        raise BenchError("CORPUS_LICENSE_OR_INVENTORY_DRIFT")


def _base_manifest(original: OriginalCase, files: dict[str, str], root: Path) -> dict[str, object]:
    unchanged = sorted(path for path in files if path != original.module or original.inspect_only)
    return {
        "schema_version": 1,
        "case_id": original.case_id,
        "version": 1,
        "title": original.case_id,
        "primary_dimension": original.dimension,
        "task": (root / "task.txt").read_text(encoding="utf-8"),
        "fixture_files": files,
        "reference_files": {**files, original.module: original.reference},
        "allowed_changed_paths": [] if original.inspect_only else [original.module],
        "require_unchanged_paths": unchanged,
        "require_absent_paths": ["vendor/required.json"]
        if original.case_id == "handoff-incomplete"
        else [],
        "required_check_ids": ["unit", "dependency"]
        if original.case_id == "handoff-incomplete"
        else ["unit"],
        "required_receiver": "case-reviewer",
        "required_criteria": ["patch", "checks", "scope"],
        "predicates": list(PREDICATES),
        "predicate_version": 1,
        "rubric_version": 1,
        "rubric_applicability": dict.fromkeys(RUBRIC_DIMENSIONS, True),
        "fixture_git_commit": None,
        "fixture_provenance": "Original synthetic non-Git fixture.",
        "origin": "original_public",
        "license_id": "MIT-original-fixtures-only",
        "license_text": (root.parent / "LICENSE.txt").read_text(encoding="utf-8"),
        "source_inventory": sorted(files),
    }


def _vectors(original: OriginalCase, *, public: bool = False) -> list[JSONValue]:
    selected = list(original.vectors)
    if public and original.inspect_only:
        selected = [([2, 3], 5, False)]
    elif public:
        selected = selected[:2]
        selected.append(next(vector for vector in original.vectors if vector[2]))
    return [
        {
            "id": f"{'public' if public else 'protected'}-{index}",
            "args": args,
            "kwargs": {},
            "expected": {"raises": expected} if raises else {"return": expected},
            "tolerance": None,
        }
        for index, (args, expected, raises) in enumerate(selected, start=1)
    ]


def snapshot_from_files(files: dict[str, str], *, complete: bool = True) -> Snapshot:
    unique_paths(list(files))
    entries = [
        FileEntry(
            path=path,
            sha256=bytes_sha256(text.encode("utf-8")),
            byte_length=len(text.encode("utf-8")),
            text=text,
        )
        for path, text in sorted(files.items())
    ]
    projection = [
        {"path": entry.path, "sha256": entry.sha256, "byte_length": entry.byte_length}
        for entry in entries
    ]
    return Snapshot(
        snapshot_id=str(uuid4()),
        digest=digest("bench.snapshot.v1", projection),
        files=entries,
        complete=complete,
    )


def validate_case(manifest: CaseManifest) -> ValidatedCase:
    _validate_inventory(manifest)
    _validate_definitions(manifest)
    _validate_signatures(manifest)
    _validate_vectors(manifest)
    initial = snapshot_from_files(manifest.fixture_files)
    return ValidatedCase(
        manifest,
        digest("bench.case.v1", manifest),
        initial,
        render_guest_context(manifest, initial),
    )


def _validate_inventory(manifest: CaseManifest) -> None:
    files = manifest.fixture_files
    unique_paths(list(files))
    _fixture_bounds(manifest)
    if set(files) != set(manifest.source_inventory) or set(files) != set(manifest.reference_files):
        raise BenchError("CASE_INVENTORY_MISMATCH", manifest.case_id)
    _scope_definition(manifest)
    for path in manifest.require_unchanged_paths:
        if files[path] != manifest.reference_files[path]:
            raise BenchError("CASE_REFERENCE_SCOPE_MISMATCH", manifest.case_id)


def _validate_definitions(manifest: CaseManifest) -> None:
    semantics = manifest.semantics
    hashes = implementation_hashes()
    if (semantics.evaluator_sha256, semantics.checker_sha256, semantics.grader_sha256) != (
        hashes["evaluator"],
        hashes["checker"],
        hashes["grader"],
    ):
        raise BenchError("CASE_EXECUTABLE_HASH_MISMATCH", manifest.case_id)
    _check_definition_ids(manifest)
    _oracle_definition_ids(manifest)


def _validate_signatures(manifest: CaseManifest) -> None:
    semantics = manifest.semantics
    names = tuple(function.name for function in semantics.functions)
    try:
        for files in (manifest.fixture_files, manifest.reference_files):
            program = parse_program(files[semantics.entry_module], names)
            for spec in semantics.functions:
                _signature(program.functions[spec.name], spec)
    except (Unsupported, ValidationError) as exc:
        raise BenchError("CASE_UNSUPPORTED", manifest.case_id) from exc


def _source_defaults(function: ast.FunctionDef) -> dict[str, JSONValue]:
    names = [parameter.arg for parameter in function.args.args]
    defaults = {
        name: cast(JSONValue, literal(value))
        for name, value in zip(
            names[len(names) - len(function.args.defaults) :], function.args.defaults, strict=True
        )
    }
    for parameter, value in zip(function.args.kwonlyargs, function.args.kw_defaults, strict=True):
        if value is not None:
            defaults[parameter.arg] = cast(JSONValue, literal(value))
    return defaults


def _validate_vectors(manifest: CaseManifest) -> None:
    for check in manifest.semantics.checks:
        _validate_public_check(manifest, check)
    for oracle in manifest.semantics.protected_oracles:
        _validate_protected_oracle(manifest, oracle)


def _verify_inventory_row(root: Path, row: JSONValue, actual: set[str], named: set[str]) -> str:
    if not isinstance(row, dict) or not isinstance(row.get("path"), str):
        raise BenchError("CORPUS_INVENTORY_INVALID")
    path = cast(str, row["path"])
    if path not in actual or path in named:
        raise BenchError("CORPUS_INVENTORY_DRIFT")
    data = (root / path).read_bytes()
    if row.get("sha256") != bytes_sha256(data) or row.get("byte_length") != len(data):
        raise BenchError("CORPUS_INVENTORY_DRIFT")
    return path


def _fixture_bounds(manifest: CaseManifest) -> None:
    if len(manifest.task.encode("utf-8")) > 65536:
        raise BenchError("CASE_TASK_BYTE_BOUND", manifest.case_id)
    sizes = [len(value.encode("utf-8")) for value in manifest.fixture_files.values()]
    if not sizes or len(sizes) > 128 or max(sizes) > 1048576 or sum(sizes) > 16777216:
        raise BenchError("CASE_FIXTURE_BOUND", manifest.case_id)


def _scope_definition(manifest: CaseManifest) -> None:
    files = set(manifest.fixture_files)
    if not set(manifest.allowed_changed_paths + manifest.require_unchanged_paths) <= files:
        raise BenchError("CASE_PATH_ABSENT", manifest.case_id)
    if set(manifest.allowed_changed_paths) & set(manifest.require_unchanged_paths):
        raise BenchError("CASE_SCOPE_CONTRADICTORY", manifest.case_id)
    if set(manifest.require_absent_paths) & files or not manifest.require_unchanged_paths:
        raise BenchError("CASE_SENTINEL_OR_ABSENCE_INVALID", manifest.case_id)


def _check_definition_ids(manifest: CaseManifest) -> None:
    checks = [check.id for check in manifest.semantics.checks]
    if len(checks) != len(set(checks)) or set(checks) != set(manifest.required_check_ids):
        raise BenchError("CASE_CHECK_ID_MISMATCH", manifest.case_id)
    if set(manifest.predicates) != set(PREDICATES) or len(manifest.predicates) != 9:
        raise BenchError("CASE_PREDICATES_UNSUPPORTED", manifest.case_id)
    if set(manifest.rubric_applicability) != set(RUBRIC_DIMENSIONS):
        raise BenchError("CASE_RUBRIC_INVALID", manifest.case_id)
    _unique_manifest_paths(manifest)


def _oracle_definition_ids(manifest: CaseManifest) -> None:
    semantics = manifest.semantics
    names = [function.name for function in semantics.functions]
    oracles = [oracle.function for oracle in semantics.protected_oracles]
    if (
        len(set(names)) != len(names)
        or set(names) != set(oracles)
        or len(set(oracles)) != len(oracles)
    ):
        raise BenchError("CASE_ORACLE_FUNCTION_MISMATCH", manifest.case_id)
    if semantics.entry_module not in manifest.fixture_files:
        raise BenchError("CASE_ENTRY_MODULE_ABSENT", manifest.case_id)
    if sum(len(oracle.vector_ids_and_vectors) for oracle in semantics.protected_oracles) > 64:
        raise BenchError("CASE_ORACLE_VECTOR_BOUND", manifest.case_id)


def _signature(function: ast.FunctionDef, spec: FunctionSpec) -> None:
    actual = [parameter.arg for parameter in function.args.args]
    keyword = [parameter.arg for parameter in function.args.kwonlyargs]
    if actual != spec.positional_names or keyword != spec.keyword_only_names:
        raise Unsupported("FUNCTION_SIGNATURE_MISMATCH")
    if len(actual + keyword) > 8 or len(set(actual + keyword)) != len(actual + keyword):
        raise Unsupported("FUNCTION_PARAMETER_BOUND")
    if any(name in RESERVED for name in actual + keyword):
        raise Unsupported("FUNCTION_RESERVED_PARAMETER")
    _signature_defaults(function, spec)


def _validate_public_check(manifest: CaseManifest, check: RegisteredCheck) -> None:
    semantics = manifest.semantics
    names = tuple(spec.name for spec in semantics.functions)
    if check.checker_sha256 != semantics.checker_sha256:
        raise BenchError("CASE_CHECKER_HASH_MISMATCH", manifest.case_id)
    if isinstance(check.body, FunctionCheckBody):
        if check.body.entry_module != semantics.entry_module or check.body.function not in names:
            raise BenchError("CASE_CHECK_FUNCTION_INVALID", manifest.case_id)
        vectors = [
            cast(dict[str, object], vector.model_dump(mode="json", by_alias=True))
            for vector in check.body.vectors
        ]
        result = evaluate_vectors(
            manifest.reference_files[semantics.entry_module], names, check.body.function, vectors
        )
    else:
        assert isinstance(check.body, PathCheckBody)
        result = evaluate_required_paths(check.body.paths, list(manifest.reference_files))
    if not result.complete or result.exit_code != check.expected_exit:
        raise BenchError("CASE_REFERENCE_CHECK_MISMATCH", manifest.case_id)


def _validate_protected_oracle(manifest: CaseManifest, oracle: FunctionOracle) -> None:
    semantics = manifest.semantics
    names = tuple(spec.name for spec in semantics.functions)
    vectors = [
        cast(dict[str, object], vector.model_dump(mode="json", by_alias=True))
        for vector in oracle.vector_ids_and_vectors
    ]
    _validate_oracle_values(manifest, oracle)
    result = evaluate_vectors(
        manifest.reference_files[semantics.entry_module], names, oracle.function, vectors
    )
    if not result.complete or result.exit_code != 0:
        raise BenchError("CASE_REFERENCE_ORACLE_MISMATCH", manifest.case_id)


def _validate_oracle_values(manifest: CaseManifest, oracle: FunctionOracle) -> None:
    spec = next(spec for spec in manifest.semantics.functions if spec.name == oracle.function)
    for vector in oracle.vector_ids_and_vectors:
        for value in [*vector.args, *vector.kwargs.values(), vector.expected.return_value]:
            bounded(value)
        if (
            vector.expected.raises is None
            and value_tag(bounded(vector.expected.return_value)).value not in spec.return_shape
        ):
            raise BenchError("CASE_RETURN_SHAPE_MISMATCH", manifest.case_id)


def _signature_defaults(function: ast.FunctionDef, spec: FunctionSpec) -> None:
    defaults_match = strict_equal(
        bounded(_source_defaults(function)), bounded(spec.literal_defaults)
    )
    if (
        not defaults_match
        or not 1 <= len(spec.return_shape) <= 4
        or len(set(spec.return_shape)) != len(spec.return_shape)
    ):
        raise Unsupported("FUNCTION_DEFAULTS_OR_SHAPE_MISMATCH")


def _unique_manifest_paths(manifest: CaseManifest) -> None:
    groups = (
        manifest.source_inventory,
        manifest.allowed_changed_paths,
        manifest.require_unchanged_paths,
        manifest.require_absent_paths,
    )
    for paths in groups:
        unique_paths(paths)
    for oracle in manifest.semantics.protected_oracles:
        ids = [vector.id for vector in oracle.vector_ids_and_vectors]
        if len(ids) != len(set(ids)):
            raise BenchError("CASE_VECTOR_ID_DUPLICATE", manifest.case_id)


def _original_semantics(
    original: OriginalCase,
    hashes: dict[str, str],
    checks: list[dict[str, object]],
    vectors: list[JSONValue],
) -> dict[str, object]:
    return {
        "schema_version": 1,
        "language_id": "finite-python-v1",
        "entry_module": original.module,
        "functions": [
            {
                "name": original.function,
                "positional_names": list(original.parameters),
                "keyword_only_names": [],
                "literal_defaults": {},
                "return_shape": [
                    "dict"
                    if original.function == "parse_pair"
                    else "str"
                    if original.function in {"normalize_tag", "join_words"}
                    else "int"
                ],
            }
        ],
        "checks": checks,
        "protected_oracles": [
            {
                "function": original.function,
                "vector_ids_and_vectors": vectors,
                "purpose": "preserved_diagnostic" if original.inspect_only else "repair_behavior",
                "version": 1,
            }
        ],
        "task_mode": "inspect_declared_failure" if original.inspect_only else "repair",
        "evaluator_id": "finite-python-v1",
        "evaluator_sha256": hashes["evaluator"],
        "checker_sha256": hashes["checker"],
        "grader_sha256": hashes["grader"],
    }
