"""Correlated account-mode validation; sensitive metadata never leaves this boundary."""

from bench.types import JSONObject, JSONValue

SUPPORTED_PLANS = frozenset({"free", "go", "plus", "pro", "prolite", "promax"})
KNOWN_PLANS = SUPPORTED_PLANS | frozenset(
    {
        "team",
        "self_serve_business_prolite",
        "self_serve_business_usage_based",
        "business",
        "ent26",
        "enterprise_cbp_automation",
        "enterprise_cbp_usage_based",
        "enterprise",
        "edu",
        "edu_plus",
        "edu_pro",
        "unknown",
    }
)
STARTUP_METHODS = frozenset({"initialize", "config/read", "mcpServerStatus/list", "account/read"})
AUTH_NOTIFICATIONS = frozenset(
    {"account/updated", "account/login/completed", "account/rateLimits/updated"}
)


def omission(
    request_id: int | None,
    method: str,
    observed: float,
    reason: str = "OMITTED_NONCRITICAL_STARTUP_METADATA",
) -> JSONObject:
    safe_method = method if method in STARTUP_METHODS | AUTH_NOTIFICATIONS else "unknown_metadata"
    return {
        "request_id": request_id,
        "method": safe_method,
        "observation_time": observed,
        "decision": reason,
    }


def account_receipt(message: JSONObject, request_id: int, observed: float) -> JSONObject:
    receipt: JSONObject = {
        "request_id": request_id,
        "method": "account/read",
        "mode": "unknown",
        "plan_enum": "unknown",
        "observation_time": observed,
        "decision": "REFUSED_UNKNOWN",
    }
    trusted = _trusted_account(message, request_id)
    if trusted is None:
        return receipt
    result, account, mode = trusted
    receipt["mode"] = mode
    if not _account_valid(account):
        return receipt
    if mode == "chatgpt":
        receipt["plan_enum"] = account["planType"]
    receipt["decision"] = _decision(result["requiresOpenaiAuth"], mode, receipt["plan_enum"])
    return receipt


def _trusted_account(
    message: JSONObject, request_id: int
) -> tuple[JSONObject, JSONObject, str] | None:
    if set(message) != {"id", "result"}:
        return None
    if type(message["id"]) is not int or message["id"] != request_id:
        return None
    result = message["result"]
    if not isinstance(result, dict) or not _result_valid(result):
        return None
    account = result.get("account")
    if not isinstance(account, dict):
        return None
    mode = account.get("type")
    if not isinstance(mode, str) or mode not in {"chatgpt", "apiKey", "amazonBedrock"}:
        return None
    return result, account, mode


def _decision(requires_auth: JSONValue, mode: str, plan: JSONValue) -> str:
    if requires_auth is not True or mode != "chatgpt":
        return "REFUSED_AUTH_MODE"
    if plan == "unknown":
        return "REFUSED_UNKNOWN"
    return "ALLOW" if plan in SUPPORTED_PLANS else "UNSUPPORTED_PROFILE"


def _result_valid(result: JSONObject) -> bool:
    if not set(result) <= {"account", "requiresOpenaiAuth", "workspaceRouting"}:
        return False
    if type(result.get("requiresOpenaiAuth")) is not bool:
        return False
    routing = result.get("workspaceRouting")
    if routing is None:
        return True
    if not isinstance(routing, dict) or set(routing) != {
        "accountRoutingOverride",
        "backendOrigin",
        "chatgptAccountId",
    }:
        return False
    return (
        routing["accountRoutingOverride"] in ("NO_CONSTRAINT", "us", "us_cr")
        and isinstance(routing["backendOrigin"], str)
        and isinstance(routing["chatgptAccountId"], str)
    )


def _account_valid(account: dict[str, JSONValue]) -> bool:
    if account["type"] == "chatgpt":
        return (
            set(account) == {"type", "email", "planType"}
            and (account["email"] is None or isinstance(account["email"], str))
            and isinstance(account["planType"], str)
            and account["planType"] in KNOWN_PLANS
        )
    if account["type"] == "apiKey":
        return set(account) == {"type"}
    return set(account) <= {"type", "usesCodexManagedCredentials"} and (
        "usesCodexManagedCredentials" not in account
        or type(account["usesCodexManagedCredentials"]) is bool
    )
