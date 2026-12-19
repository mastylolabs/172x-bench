"""Supported primitive semantics, alternative solutions, capability and allocation refusals."""

import pytest

from bench.cases import get_case, list_cases, validate_case
from bench.checker import evaluate_vectors
from bench.evaluator import evaluate_source
from bench.evaluator_values import Value


def test_ten_original_cases_references_and_protected_edges() -> None:
    cases = list_cases()
    assert len(cases) == 10
    assert len({case.case_id for case in cases}) == 10
    assert len({case.primary_dimension for case in cases}) == 5
    for case in cases:
        validated = validate_case(case)
        assert validated.initial_snapshot.complete
        assert case.require_unchanged_paths
        assert all(
            len(oracle.vector_ids_and_vectors) >= 4 for oracle in case.semantics.protected_oracles
        )
        assert case.license_id == "MIT-original-fixtures-only"
        assert "not license the application" in case.license_text


@pytest.mark.parametrize(
    "expression,expected",
    [
        ("text.strip().lower()", "abc"),
        ("text.lstrip().rstrip().lower()", "abc"),
        ("text.strip().upper().lower()", "abc"),
    ],
)
def test_multiple_supported_normalization_solutions(expression: str, expected: str) -> None:
    source = (
        "def normalize_tag(text):\n    if type(text) is not str:\n"
        '        raise ValueError("text")\n'
        f"    return {expression}\n"
    )
    observed = evaluate_source(source, ("normalize_tag",), "normalize_tag", [" AbC "], {})
    assert observed.status == "return" and observed.value == expected


@pytest.mark.parametrize(
    "source",
    [
        "import os\ndef f(x):\n    return x\n",
        "class C:\n    pass\ndef f(x):\n    return x\n",
        "def f(x):\n    return eval(x)\n",
        "def f(x):\n    return x.__class__\n",
        "def f(x):\n    return getattr(x, 'strip')()\n",
        "def f(x):\n    return [y for y in x]\n",
        "def f(x):\n    for y in x:\n        return y\n",
        "def f(x):\n    return f(x)\n",
        "def f(x: unknown()):\n    return x\n",
        "def f(x):\n    x[0] = 7\n    return x\n",
        "def f(x):\n    return 2 ** x\n",
        "def f(x):\n    return x.bit_length()\n",
        "def f(x):\n    return (lambda: x)()\n",
        "def f(*x):\n    return 1\n",
        "def f(x):\n    return id(x)\n",
    ],
)
def test_forbidden_forms_are_typed_unknown(source: str) -> None:
    observed = evaluate_source(source, ("f",), "f", ["x"], {})
    assert observed.status == "unsupported"
    assert observed.reason is not None


@pytest.mark.parametrize(
    "expression",
    ["'x' * 9223372036854775807", "[0] * 129", "'x'.replace('', 'y' * 4096)", "int('9' * 100)"],
)
def test_amplification_is_refused_before_large_allocation(expression: str) -> None:
    observed = evaluate_source(f"def f(x):\n    return {expression}\n", ("f",), "f", [0], {})
    assert observed.status == "unsupported"


@pytest.mark.parametrize(
    "source,args,expected",
    [
        ("def f(x):\n    return x // 3\n", [-7], -3),
        ("def f(x):\n    return x % 3\n", [-7], 2),
        ("def f(x):\n    return x[1:4:2]\n", ["abcdef"], "bd"),
        ("def f(x):\n    return isinstance(x, (int, str))\n", [True], True),
        ("def f(x):\n    return bool(x) and x\n", [0], False),
        ("def f(x):\n    return min(x)\n", [[3, -1, 2]], -1),
    ],
)
def test_pinned_primitive_semantics(source: str, args: list[Value], expected: Value) -> None:
    observed = evaluate_source(source, ("f",), "f", args, {})
    assert observed.status == "return" and type(observed.value) is type(expected)
    assert observed.value == expected


def test_exact_typed_equality_and_unsupported_never_pass() -> None:
    vector: list[dict[str, object]] = [
        {"id": "strict", "args": [True], "kwargs": {}, "expected": {"return": 1}}
    ]
    assert evaluate_vectors("def f(x):\n    return x\n", ("f",), "f", vector).exit_code == 1
    unsupported = evaluate_vectors("def f(x):\n    return eval(x)\n", ("f",), "f", vector)
    assert not unsupported.complete and unsupported.exit_code is None


def test_parser_preserves_colons_and_validation_rejects_bool() -> None:
    parser = get_case("patch-parse")
    observed = evaluate_source(
        parser.reference_files["parser.py"], ("parse_pair",), "parse_pair", [" k :v:tail "], {}
    )
    assert observed.value == {"key": "k", "value": "v:tail"}
    validation = get_case("patch-validation")
    observed = evaluate_source(
        validation.reference_files["validation.py"],
        ("validate_count",),
        "validate_count",
        [True],
        {},
    )
    assert observed.status == "raises" and observed.exception == "ValueError"


@pytest.mark.parametrize(
    "value",
    [2**63, -(2**63) - 1, 1.000001e12, float("inf"), "a" * 4097, [0] * 129],
)
def test_unsupported_value_bounds_cannot_become_return_or_correctness_failure(value: Value) -> None:
    observed = evaluate_source("def f(x):\n    return x\n", ("f",), "f", [value], {})
    assert observed.status == "unsupported"


def test_encoded_control_string_bound_is_checked_before_json_allocation() -> None:
    from bench.evaluator_values import Unsupported, bounded

    with pytest.raises(Unsupported, match="VALUE_ENCODED_BOUND"):
        bounded("\x00" * 4096)


def test_ast_source_node_and_depth_limits_remain_typed_unknown() -> None:
    sources = (
        "def f(x):\n    return x\n" + "# " + "a" * 65536,
        "def f(x):\n    return " + "1 + " * 2100 + "1\n",
        "def f(x):\n    return " + "-" * 40 + "x\n",
    )
    for source in sources:
        observed = evaluate_source(source, ("f",), "f", [1], {})
        assert observed.status == "unsupported"


@pytest.mark.parametrize("name", ["min", "max"])
@pytest.mark.parametrize(
    "arguments,status,value,exception",
    [
        ("", "raises", None, "TypeError"),
        ("1", "raises", None, "TypeError"),
        ("True", "raises", None, "TypeError"),
        ("None", "raises", None, "TypeError"),
        ("[]", "raises", None, "ValueError"),
        ("{}", "raises", None, "ValueError"),
        ("[1]", "return", 1, None),
        ("1, 1", "return", 1, None),
        ("'a'", "return", "a", None),
        ("{'a': 1}", "return", "a", None),
    ],
)
def test_minimum_maximum_arity_iterability_and_empty_sequence_parity(
    name: str, arguments: str, status: str, value: Value, exception: str | None
) -> None:
    source = f"def f():\n    return {name}({arguments})\n"
    observed = evaluate_source(source, ("f",), "f", [], {})
    assert observed.status == status and observed.value == value and observed.exception == exception


@pytest.mark.parametrize("name", ["bool", "str", "int", "len", "abs", "type", "min", "max"])
def test_symbolic_type_tag_builtin_operands_are_unknown_not_known_exception(name: str) -> None:
    observed = evaluate_source(f"def f():\n    return {name}(int)\n", ("f",), "f", [], {})
    assert observed.status == "unsupported" and observed.exception is None


@pytest.mark.parametrize(
    "body",
    [
        "if int:\n        return 7\n    return 0",
        "return int and 7",
        "return int or 7",
        "return 7 if int else 0",
        "return not int",
        "return False or int",
        "return True and int",
        "return min(1, int)",
        "return max(int, 1)",
        "return 'abc'[int:]",
        "return bool(int, 1)",
    ],
)
def test_symbolic_type_tag_never_uses_python_enum_truth_or_value_context(body: str) -> None:
    observed = evaluate_source(f"def f():\n    {body}\n", ("f",), "f", [], {})
    assert observed.status == "unsupported" and observed.exception is None


@pytest.mark.parametrize("expression", ["type(1) == int", "type(1) is int", "type(1) is not str"])
def test_explicit_symbolic_type_comparison_remains_supported(expression: str) -> None:
    observed = evaluate_source(f"def f():\n    return {expression}\n", ("f",), "f", [], {})
    assert observed.status == "return" and observed.value is True
