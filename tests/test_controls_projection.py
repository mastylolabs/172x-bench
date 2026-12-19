"""Pinned config DTO projection keeps the controls while omitting private values."""

from pathlib import Path
from typing import cast

import pytest

from bench.adapters.controls import (
    SOURCE_INVOCATION_CONTROLS,
    config_receipt,
    disabled_flags,
    invocation,
)
from bench.adapters.registry import RESOURCES
from bench.jsonio import canonical_bytes
from bench.types import JSONObject, JSONValue


def config_projection() -> JSONObject:
    return {
        "agents": {"enabled": False},
        "skills": {"bundled": {"enabled": False}, "include_instructions": False},
        "cloud": {"skills": {"enabled": False}},
        "mcp_servers": {},
        "web_search": "disabled",
        "allow_login_shell": False,
        "shell_environment_policy": {"inherit": "none"},
        "cli_auth_credentials_store": "file",
        "project_doc_max_bytes": 0,
        "model_catalog_json": str(RESOURCES / "catalog.json"),
        "features": dict.fromkeys(disabled_flags(), False),
        # API Config.ToolsV2 declares this sole field, with no flatten map.
        "tools": {"web_search": None},
    }


def receipt(config: JSONObject) -> JSONObject:
    return config_receipt(config_reply(config), 2, 1.0)


def config_reply(config: JSONObject) -> JSONObject:
    origins: JSONObject = {
        name: {"name": {"type": "sessionFlags"}, "version": "synthetic-layer-fingerprint"}
        for name in SOURCE_INVOCATION_CONTROLS
    }
    return {"id": 2, "result": {"config": config, "origins": origins}}


def test_source_only_toggles_stay_disabled_and_are_never_claimed_as_reported() -> None:
    observed = receipt(config_projection())
    assert observed["decision"] == "ALLOW" and observed["disabled_feature_count"] == 39
    assert observed["control_mismatches"] == []
    assert observed["source_invocation_only_controls"] == list(SOURCE_INVOCATION_CONTROLS)
    assert observed["source_control_origins"] == [
        {"control": name, "origin": "sessionFlags"} for name in SOURCE_INVOCATION_CONTROLS
    ]
    argv, _environment = invocation(Path("/synthetic-binary"), Path("/synthetic-private"))
    for name in SOURCE_INVOCATION_CONTROLS:
        assert name + "=false" in argv


@pytest.mark.parametrize("flag", disabled_flags())
@pytest.mark.parametrize("value", [True, 0, None])
def test_every_reported_feature_requires_literal_false(flag: str, value: JSONValue) -> None:
    config = config_projection()
    cast(JSONObject, config["features"])[flag] = value
    observed = receipt(config)
    assert observed["decision"] == "REFUSED_CONTROL_DRIFT"
    assert (
        cast(list[JSONObject], observed["control_mismatches"])[0]["control"] == "features." + flag
    )


@pytest.mark.parametrize(
    "tools",
    [
        None,
        {},
        {"web_search": True},
        {"web_search": None, "update_plan": {"enabled": False}},
        {"web_search": None, "experimental_request_user_input": {"enabled": True}},
    ],
)
def test_unexpected_or_expanded_tools_projection_is_refused(tools: JSONValue) -> None:
    config = config_projection()
    config["tools"] = tools
    observed = receipt(config)
    assert observed["decision"] == "REFUSED_CONTROL_DRIFT"
    assert observed["control_mismatches"] == [
        {"control": "tools", "observed_type": "null" if tools is None else "object"}
    ]


@pytest.mark.parametrize(
    "name",
    [
        "agents",
        "skills",
        "cloud",
        "mcp_servers",
        "web_search",
        "allow_login_shell",
        "shell_environment_policy",
        "cli_auth_credentials_store",
        "project_doc_max_bytes",
        "model_catalog_json",
    ],
)
def test_every_reported_control_is_still_required(name: str) -> None:
    config = config_projection()
    del config[name]
    observed = receipt(config)
    assert observed["decision"] == "REFUSED_CONTROL_DRIFT"
    assert any(
        row["observed_type"] == "missing"
        for row in cast(list[JSONObject], observed["control_mismatches"])
    )


def test_diagnostics_emit_only_declared_names_and_finite_types() -> None:
    config = config_projection()
    config["web_search"] = "PRIVATE_VALUE_SENTINEL"
    config["mcp_servers"] = {"PRIVATE_KEY_SENTINEL": {"token": "PRIVATE_TOKEN_SENTINEL"}}
    config["PRIVATE_ACCOUNT_FIELD"] = {"email": "PRIVATE_EMAIL_SENTINEL"}
    observed = receipt(config)
    assert observed["control_mismatches"] == [
        {"control": "mcp_servers", "observed_type": "object"},
        {"control": "web_search", "observed_type": "string"},
    ]
    assert b"PRIVATE_" not in canonical_bytes(observed)
    assert b"sha256" not in canonical_bytes(observed)


def test_valid_controls_cannot_override_invalid_response_correlation() -> None:
    reply = config_reply(config_projection())
    assert config_receipt(reply, True, 1.0)["decision"] == "REFUSED_CONTROL_DRIFT"
    observed = config_receipt(reply, 3, 1.0)
    assert observed["decision"] == "REFUSED_CONTROL_DRIFT"
    assert observed["control_mismatches"] == [
        {"control": "response_envelope", "observed_type": "object"}
    ]


@pytest.mark.parametrize("name", SOURCE_INVOCATION_CONTROLS)
@pytest.mark.parametrize(
    "origin",
    [
        None,
        {},
        {"name": {"type": "sessionFlags"}, "version": ""},
        {"name": {"type": "sessionFlags"}, "version": "x" * 129},
        {"name": {"type": "sessionFlags"}, "version": "\ud800"},
        {"name": {"type": "sessionFlags"}, "version": "\n"},
        {"name": {"type": "sessionFlags"}, "version": "\U0001f600" * 33},
        {"name": {"type": "sessionFlags"}, "version": True},
        {"name": {"type": "sessionFlags", "extra": "PRIVATE_VALUE"}, "version": "x"},
        {"name": {"type": "user", "file": "PRIVATE_PATH"}, "version": "x"},
        {"name": {"type": "UNKNOWN_PRIVATE_ORIGIN"}, "version": "x"},
        {
            "name": {"type": "legacyManagedConfigTomlFromFile", "file": "PRIVATE_PATH"},
            "version": "x",
        },
        {"name": {"type": "legacyManagedConfigTomlFromMdm"}, "version": "x"},
        {"name": {"type": "mdm", "domain": "PRIVATE_DOMAIN", "key": "PRIVATE_KEY"}, "version": "x"},
        {"name": {"type": "enterpriseManaged", "id": "PRIVATE_ID"}, "version": "x"},
    ],
)
def test_unreported_toggles_require_exact_session_flags_origin(
    name: str, origin: JSONValue
) -> None:
    reply = config_reply(config_projection())
    result = cast(JSONObject, reply["result"])
    cast(JSONObject, result["origins"])[name] = origin
    observed = config_receipt(reply, 2, 1.0)
    assert observed["decision"] == "REFUSED_CONTROL_DRIFT"
    assert cast(list[JSONObject], observed["control_mismatches"])[0]["control"] == name
    assert b"PRIVATE_" not in canonical_bytes(observed)
    assert b"synthetic-layer-fingerprint" not in canonical_bytes(observed)


@pytest.mark.parametrize("origins", [None, {}, "PRIVATE_ORIGINS", []])
def test_missing_or_malformed_origins_refuse_without_persisting_unrelated_fields(
    origins: JSONValue,
) -> None:
    reply = config_reply(config_projection())
    cast(JSONObject, reply["result"])["origins"] = origins
    observed = config_receipt(reply, 2, 1.0)
    assert observed["decision"] == "REFUSED_CONTROL_DRIFT"
    assert len(cast(list[JSONObject], observed["control_mismatches"])) == 2
    assert b"PRIVATE_" not in canonical_bytes(observed)


def test_only_declared_origins_are_inspected_or_retained() -> None:
    reply = config_reply(config_projection())
    origins = cast(JSONObject, cast(JSONObject, reply["result"])["origins"])
    origins["PRIVATE_UNRELATED_PATH"] = {"PRIVATE_METADATA": "PRIVATE_VALUE"}
    observed = config_receipt(reply, 2, 1.0)
    assert observed["decision"] == "ALLOW"
    assert b"PRIVATE_" not in canonical_bytes(observed)
    assert b"version" not in canonical_bytes(observed)
