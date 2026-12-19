"""Stdlib-only fixed bootstrap for fresh isolated finite check/grader observers."""

import hashlib
import importlib
import json
import platform
import sys
import tempfile
import unicodedata
from pathlib import Path
from typing import cast

type Wire = bool | int | float | str | list[Wire] | dict[str, Wire] | None
MODULES = frozenset(
    {"__init__", "evaluator", "evaluator_syntax", "evaluator_values", "evaluator_ops", "checker"}
)


def _write_modules(root: Path, modules: dict[str, Wire]) -> None:
    if set(modules) != MODULES:
        raise ValueError("FIRST_PARTY_MODULES_INVALID")
    package = root / "bench"
    package.mkdir(mode=0o700)
    for name, item in modules.items():
        if not isinstance(item, dict) or set(item) != {"source", "sha256"}:
            raise ValueError("FIRST_PARTY_MODULES_INVALID")
        source = item["source"]
        if not isinstance(source, str) or len(source.encode("utf-8")) > 262144:
            raise ValueError("FIRST_PARTY_MODULE_BOUND")
        if hashlib.sha256(source.encode("utf-8")).hexdigest() != item["sha256"]:
            raise ValueError("FIRST_PARTY_MODULE_HASH")
        (package / (name + ".py")).write_text(source, encoding="utf-8")


def main() -> None:
    data = sys.stdin.buffer.read(4194305)
    if len(data) > 4194304:
        raise ValueError("JOB_BOUND")
    job = json.loads(data)
    if set(job) != {"job_id", "snapshot_digest", "modules", "evaluation"}:
        raise ValueError("JOB_INVALID")
    with tempfile.TemporaryDirectory(prefix="bench-observer-", dir="/tmp") as directory:
        root = Path(directory)
        _write_modules(root, cast(dict[str, Wire], job["modules"]))
        sys.path.insert(0, str(root))
        checker = importlib.import_module("bench.checker")
        evaluation = job["evaluation"]
        if evaluation["kind"] == "function_vectors":
            result = checker.evaluate_vectors(
                evaluation["source"],
                tuple(evaluation["declared"]),
                evaluation["function"],
                evaluation["vectors"],
            )
        elif evaluation["kind"] == "required_paths":
            result = checker.evaluate_required_paths(
                evaluation["paths"], evaluation["present_paths"]
            )
        else:
            raise ValueError("JOB_KIND_INVALID")
        output = {
            "job_id": job["job_id"],
            "snapshot_digest": job["snapshot_digest"],
            "evaluation": result.to_dict(),
            "python": platform.python_version(),
            "unicode": unicodedata.unidata_version,
        }
        sys.stdout.write(
            json.dumps(output, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
        )
        sys.stdout.flush()
        raise SystemExit(result.exit_code if result.complete else 3)


if __name__ == "__main__":
    main()
