"""Trusted two-marker guest context rendering over already validated finite data."""

import json
from pathlib import Path

from bench.exceptions import BenchError
from bench.jsonio import bytes_sha256, digest
from bench.models import CaseManifest, GuestContext, Snapshot


def render_guest_context(manifest: CaseManifest, initial_snapshot: Snapshot) -> GuestContext:
    template = Path(__file__).with_name("guest-context-template-v1.txt").read_bytes()
    markers = (b"{{allowed_changed_paths_json}}", b"{{registered_check_ids_json}}")
    if any(template.count(marker) != 1 for marker in markers):
        raise BenchError("TRUSTED_TEMPLATE_INVALID")
    approved = sorted(manifest.allowed_changed_paths)
    check_ids = sorted(manifest.required_check_ids)
    available = {entry.path for entry in initial_snapshot.files}
    if not set(approved) <= available:
        raise BenchError("CONTEXT_EDIT_PATH_ABSENT")
    values = [
        json.dumps(items, ensure_ascii=True, separators=(",", ":")).encode("ascii")
        for items in (approved, check_ids)
    ]
    first, middle = template.split(markers[0])
    middle, last = middle.split(markers[1])
    rendered = first + values[0] + middle + values[1] + last
    if len(rendered) > 65536:
        raise BenchError("CONTEXT_TOO_LARGE")
    parameters = {
        "schema_version": 1,
        "allowed_changed_paths": approved,
        "registered_check_ids": check_ids,
        "check_definition_hashes": [
            digest("bench.check.v1", check) for check in manifest.semantics.checks
        ],
        "initial_inventory_sha256": initial_snapshot.digest,
    }
    return GuestContext(
        template_sha256=bytes_sha256(template),
        case_manifest_sha256=digest("bench.case.v1", manifest),
        parameter_projection_sha256=digest("bench.context.parameters.v1", parameters),
        rendered_sha256=bytes_sha256(rendered),
        rendered_text=rendered.decode("utf-8"),
    )
