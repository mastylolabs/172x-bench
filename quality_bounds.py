"""Fail the dev gate on C complexity, >100-line functions, or undocumented >50-line functions."""

import ast
import importlib
import json
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Protocol, cast


class ComplexityBlock(Protocol):
    @property
    def name(self) -> str: ...

    @property
    def lineno(self) -> int: ...

    @property
    def complexity(self) -> int: ...


CCVisitor = Callable[[ast.AST], Sequence[ComplexityBlock]]


def judgments(path: Path) -> dict[str, str]:
    data: object = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("quality judgments must be a string-to-reason object")
    result: dict[str, str] = {}
    for key, reason in data.items():
        if not isinstance(key, str) or not isinstance(reason, str) or not reason.strip():
            raise ValueError("every quality judgment needs an exact function key and reason")
        result[key] = reason
    return result


class Bounds(ast.NodeVisitor):
    def __init__(self, path: Path, reasons: dict[str, str], calculate: CCVisitor) -> None:
        self.path = path.as_posix()
        self.reasons = reasons
        self.calculate = calculate
        self.scope: list[str] = []
        self.failures: list[str] = []
        self.checked = 0
        self.maximum = 0
        self.documented: set[str] = set()

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._function(node)

    def _function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        key = f"{self.path}:{'.'.join([*self.scope, node.name])}"
        lines = (node.end_lineno or node.lineno) - node.lineno + 1
        block = next(
            item
            for item in self.calculate(node)
            if item.name == node.name and item.lineno == node.lineno
        )
        self.checked += 1
        self.maximum = max(self.maximum, block.complexity)
        self._bounds(key, lines, block.complexity)
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    def _bounds(self, key: str, lines: int, complexity: int) -> None:
        if complexity > 10:
            self.failures.append(f"{key}: complexity {complexity} exceeds A/B")
        if lines > 100:
            self.failures.append(f"{key}: {lines} lines exceeds 100")
        elif lines > 50:
            if key not in self.reasons:
                self.failures.append(f"{key}: {lines} lines requires documented judgment")
            else:
                self.documented.add(key)


def main() -> int:
    reasons = judgments(Path("quality-bounds.json"))
    module = importlib.import_module("radon.complexity")
    calculate = cast(CCVisitor, module.cc_visit_ast)
    paths = sorted(
        {*Path("src").rglob("*.py"), *Path("tests").rglob("*.py"), Path("quality_bounds.py")}
    )
    failures: list[str] = []
    checked = 0
    maximum = 0
    documented: set[str] = set()
    for path in paths:
        visitor = Bounds(Path(path), reasons, calculate)
        visitor.visit(ast.parse(Path(path).read_text(encoding="utf-8")))
        failures.extend(visitor.failures)
        checked += visitor.checked
        maximum = max(maximum, visitor.maximum)
        documented.update(visitor.documented)
    failures.extend(f"{key}: obsolete judgment" for key in sorted(set(reasons) - documented))
    for failure in failures:
        print(failure)
    print(
        f"Checked {checked} functions; maximum complexity {maximum}; judgments {len(documented)}."
    )
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
