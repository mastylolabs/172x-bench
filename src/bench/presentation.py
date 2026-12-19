"""Inert terminal and Markdown data presentation with no private error contents."""

import json
import re
import unicodedata
from collections.abc import Mapping

from bench.types import JSONValue


def inert_text(value: str) -> str:
    """Encode terminal controls and Unicode direction/format authority as visible data."""
    return "".join(_inert_character(character) for character in value)


def _inert_character(character: str) -> str:
    category = unicodedata.category(character)
    if category in {"Cc", "Cf", "Cs"}:
        code = ord(character)
        return f"\\u{code:04x}" if code <= 0xFFFF else f"\\U{code:08x}"
    return character


def markdown_data(value: str) -> str:
    """Preserve data while disabling all Markdown, HTML, URL and fence delimiters."""
    if re.fullmatch(
        r"[0-9a-f]{64}|[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", value
    ):
        return value
    value = inert_text(value)
    delimiters = set("\\`*_{}[]()<>!#|:./@&=+-~\"'")
    return "".join(f"&#{ord(char)};" if char in delimiters else char for char in value)


def safe_identifier(value: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value):
        return value
    return "withheld"


def safe_error(code: str, object_id: str, remedy: str) -> dict[str, JSONValue]:
    return {
        "command_outcome": "refused",
        "error": {
            "code": safe_identifier(code),
            "object_id": safe_identifier(object_id) if object_id else None,
            "remedy": inert_text(remedy)[:512],
        },
    }


def terminal_json(value: object) -> str:
    # JSON encodes input controls; only renderer-owned structural newlines remain literal.
    return json.dumps(value, ensure_ascii=True, indent=2, allow_nan=False)


def markdown_records(value: JSONValue, prefix: str = "") -> list[str]:
    """Use labeled line records rather than wide tables; never clip binding identities."""
    if isinstance(value, dict):
        return _mapping_records(value, prefix)
    if isinstance(value, list):
        return _sequence_records(value, prefix)
    rendered = value if isinstance(value, str) else json.dumps(value, allow_nan=False)
    return [f"- {markdown_data(prefix)}: {markdown_data(rendered)}"]


def _mapping_records(value: Mapping[str, JSONValue], prefix: str) -> list[str]:
    rows: list[str] = []
    if not value:
        rows.append(f"- {markdown_data(prefix)}: empty object")
    for key, item in value.items():
        name = f"{prefix}.{key}" if prefix else key
        rows.extend(markdown_records(item, name))
    return rows


def _sequence_records(value: list[JSONValue], prefix: str) -> list[str]:
    rows = [f"- {markdown_data(prefix)}: {len(value)} records"]
    for index, item in enumerate(value):
        rows.extend(markdown_records(item, f"{prefix}[{index}]"))
    return rows
