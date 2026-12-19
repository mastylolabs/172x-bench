"""Exact host invocation and finite effective-config validation."""

from pathlib import Path

from bench.adapters.registry import RESOURCES, controls
from bench.exceptions import BenchError
from bench.types import JSONObject, JSONValue

SOURCE_INVOCATION_CONTROLS = (
    "tools.update_plan.enabled",
    "tools.experimental_request_user_input.enabled",
)


def disabled_flags() -> list[str]:
    flags = controls()["disabled_flags"]
    if not isinstance(flags, list) or len(flags) != 39:
        raise BenchError("PROFILE_CONTROL_DRIFT")
    return [value for value in flags if isinstance(value, str)]


def invocation(binary: Path, private: Path) -> tuple[list[str], dict[str, str]]:
    argv = [str(binary), "app-server", "--listen", "stdio://"]
    for flag in disabled_flags():
        argv.extend(["--disable", flag])
    argv.extend(["--enable", "skip_host_skill_discovery"])
    settings = [
        'web_search="disabled"',
        "mcp_servers={}",
        "project_doc_max_bytes=0",
        'cli_auth_credentials_store="file"',
        "agents.enabled=false",
        "allow_login_shell=false",
        'shell_environment_policy.inherit="none"',
        'model_reasoning_effort="low"',
        "tools.update_plan.enabled=false",
        "tools.experimental_request_user_input.enabled=false",
        "skills.bundled.enabled=false",
        "skills.include_instructions=false",
        "cloud.skills.enabled=false",
        "model_catalog_json=" + '"' + str(RESOURCES / "catalog.json") + '"',
    ]
    for setting in settings:
        argv.extend(["-c", setting])
    return argv, {
        "PATH": "/opt/homebrew/bin:/usr/bin:/bin",
        "HOME": str(private),
        "CODEX_HOME": str(private),
    }


def _lookup(value: JSONValue, *keys: str) -> JSONValue:
    current = value
    for key in keys:
        if not isinstance(current, dict):
            return None
        current = current.get(key)
    return current


def config_receipt(reply: JSONObject, request_id: int, observed: float) -> JSONObject:
    envelope = (
        set(reply) == {"id", "result"},
        type(request_id) is int,
        type(reply.get("id")) is int,
        reply.get("id") == request_id,
    )
    mismatches = _config_mismatches(reply.get("result"))
    if not all(envelope):
        mismatches.insert(0, {"control": "response_envelope", "observed_type": "object"})
    valid = not mismatches
    mismatch_wire: list[JSONValue] = list(mismatches)
    origin_wire: list[JSONValue] = list(_source_origin_receipts(reply.get("result")))
    return {
        "request_id": request_id,
        "method": "config/read",
        "observation_time": observed,
        "decision": "ALLOW" if valid else "REFUSED_CONTROL_DRIFT",
        "disabled_feature_count": 39 if valid else None,
        "source_invocation_only_controls": list(SOURCE_INVOCATION_CONTROLS),
        "source_control_origins": origin_wire,
        "control_mismatches": mismatch_wire,
    }


def _config_valid(result: JSONValue) -> bool:
    return not _config_mismatches(result)


def _required_controls() -> dict[tuple[str, ...], JSONValue]:
    return {
        ("agents", "enabled"): False,
        ("skills", "bundled", "enabled"): False,
        ("skills", "include_instructions"): False,
        ("cloud", "skills", "enabled"): False,
        ("mcp_servers",): {},
        ("web_search",): "disabled",
        ("allow_login_shell",): False,
        ("shell_environment_policy", "inherit"): "none",
        ("cli_auth_credentials_store",): "file",
        ("project_doc_max_bytes",): 0,
        ("model_catalog_json",): str(RESOURCES / "catalog.json"),
    }


def _config_mismatches(result: JSONValue) -> list[JSONObject]:
    config = _lookup(result, "config")
    required = _required_controls()
    required.update({("features", flag): False for flag in disabled_flags()})
    mismatches: list[JSONObject] = []
    for keys, expected in required.items():
        observed = _lookup(config, *keys)
        if type(observed) is not type(expected) or observed != expected:
            mismatches.append(
                {"control": ".".join(keys), "observed_type": _observed_type(config, keys)}
            )
    if not _tools_projection(_lookup(config, "tools")):
        mismatches.append({"control": "tools", "observed_type": _observed_type(config, ("tools",))})
    mismatches.extend(_source_origin_mismatches(result))
    return mismatches


def _source_origin_receipts(result: JSONValue) -> list[JSONObject]:
    return [
        {
            "control": name,
            "origin": _origin_kind(_lookup(result, "origins", name)),
        }
        for name in SOURCE_INVOCATION_CONTROLS
    ]


def _source_origin_mismatches(result: JSONValue) -> list[JSONObject]:
    mismatches: list[JSONObject] = []
    for name in SOURCE_INVOCATION_CONTROLS:
        if _origin_kind(_lookup(result, "origins", name)) != "sessionFlags":
            mismatches.append(
                {
                    "control": name,
                    "observed_type": _observed_type(result, ("origins", name)),
                    "reason": "REFUSED_CONTROL_ORIGIN",
                }
            )
    return mismatches


def _origin_kind(metadata: JSONValue) -> str:
    if metadata is None:
        return "missing"
    if not isinstance(metadata, dict) or set(metadata) != {"name", "version"}:
        return "malformed"
    if not _origin_version_valid(metadata["version"]):
        return "malformed"
    name = metadata["name"]
    if not isinstance(name, dict):
        return "malformed"
    kind = name.get("type")
    if kind == "sessionFlags":
        return "sessionFlags" if set(name) == {"type"} else "malformed"
    if isinstance(kind, str) and kind in {
        "mdm",
        "enterpriseManaged",
        "legacyManagedConfigTomlFromFile",
        "legacyManagedConfigTomlFromMdm",
    }:
        return "managed"
    return "unsupported"


def _origin_version_valid(version: JSONValue) -> bool:
    if not isinstance(version, str) or not 1 <= len(version) <= 128:
        return False
    try:
        encoded = version.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return len(encoded) <= 128 and not any(ord(char) < 32 for char in version)


def _tools_projection(value: JSONValue) -> bool:
    # Pinned v2 Config serializes ToolsV2, whose only field is web_search.
    # Core consumes both explicit disabled CLI toggles before this API projection.
    # Never mislabel the deliberately unreported toggles as observed false.
    if not isinstance(value, dict) or set(value) != {"web_search"}:
        return False
    return value["web_search"] is None or isinstance(value["web_search"], dict)


def _observed_type(value: JSONValue, keys: tuple[str, ...]) -> str:
    current = value
    for key in keys:
        if not isinstance(current, dict) or key not in current:
            return "missing"
        current = current[key]
    return {
        type(None): "null",
        bool: "boolean",
        int: "integer",
        float: "number",
        str: "string",
        list: "array",
        dict: "object",
    }.get(type(current), "unknown")
