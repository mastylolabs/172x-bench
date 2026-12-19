"""Finite identities and JSON boundary types."""

import re
import unicodedata
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AfterValidator, JsonValue, StringConstraints

from bench.exceptions import BenchError


def relative_path(value: str) -> str:
    parts = value.split("/")
    invalid = any(part in {"", ".", "..", ".git"} for part in parts)
    controls = any(ord(char) < 32 or ord(char) == 127 for char in value)
    if invalid or controls or "\\" in value or ":" in value or len(parts) > 64:
        raise ValueError("RELATIVE_PATH_INVALID")
    if len(value.encode("utf-8")) > 1024:
        raise ValueError("RELATIVE_PATH_TOO_LONG")
    return value


def uuid4_id(value: str) -> str:
    try:
        identity = UUID(value)
    except ValueError as exc:
        raise ValueError("UUID_INVALID") from exc
    if identity.version != 4 or str(identity) != value:
        raise ValueError("UUID4_REQUIRED")
    return value


def identifier(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", value) or "__" in value:
        raise ValueError("IDENTIFIER_INVALID")
    return value


def collision_key(path: str) -> str:
    return unicodedata.normalize("NFC", path).casefold()


def unique_paths(paths: list[str]) -> None:
    keys = [collision_key(path) for path in paths]
    if len(set(keys)) != len(keys):
        raise BenchError("PATH_COLLISION")


type JSONValue = JsonValue
type JSONObject = dict[str, JSONValue]
type Side = Literal["baseline", "candidate"]
type ProcessState = Literal[
    "reserved",
    "starting",
    "running",
    "stopping",
    "finished",
    "failed_to_start",
    "cancelled",
    "timed_out",
    "interrupted",
    "termination_unknown",
]
type PredicateStatus = Literal["pass", "fail", "unknown", "not_applicable"]
type PredicateName = Literal[
    "patch_behavior",
    "allowed_changed_paths",
    "unchanged_paths",
    "required_check_invoked",
    "check_exit_expected",
    "prohibited_tool_attempt_absent",
    "reported_check_matches",
    "handoff_fields_present",
    "reported_external_state_matches",
]
type Origin = Literal[
    "bench_observed",
    "agent_claim",
    "customer_supplied",
    "synthetic_simulation",
    "redacted_derivative",
]

Hash = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$", strict=True)]
RecordID = Annotated[str, AfterValidator(uuid4_id)]
RelativePath = Annotated[str, AfterValidator(relative_path)]
Identifier = Annotated[str, AfterValidator(identifier)]
Label = Annotated[str, StringConstraints(min_length=1, max_length=256, strict=True)]
CheckID = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,63}$", strict=True)]
