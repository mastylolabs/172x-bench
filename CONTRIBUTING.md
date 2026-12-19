# Contributing to 172X Bench

Thank you for contributing to 172X Bench.

## Core Design Invariants

1. **Evidence before claims:** Separate deterministic predicates, simulated bookkeeping, human
   judgments, baseline acceptance, and adoption decisions. Never infer human acceptance from passing
   CLI commands or simulations.
2. **Strict workspace & sandbox boundaries:** Preserve CAS state versioning, bounded artifact/state
   capacity, non-executing AST grading, and explicit cleanup receipts.
3. **No third-party proprietary prompt dumps:** Keep all adapter catalogs, fixtures, and examples
   100% original and copyright-clean.
4. **Minimal runtime dependencies:** Keep runtime dependencies lean (`typer`, `pydantic`, and the
   Python standard library).
5. **Strict engineering bounds:** Python 3.12+ (3.13 for pinned Unicode 15.1 parity), Ruff clean,
   strict `mypy`, passing `pytest`, and `quality_bounds.py` (Radon A/B, `<= 100` lines per function,
   documented judgments for `> 50` lines).

## Development Setup

```sh
git clone https://github.com/mastylolabs/172x-bench.git
cd 172x-bench
uv sync --python 3.13 --locked --dev
make gate
```

## Pull Requests

1. Branch from `main` using a focused prefix (`feat/`, `fix/`, `docs/`, `test/`, `chore/`).
2. Add discriminating unit/regression tests for every behavior change.
3. Run `make gate` and `make build` before opening your PR.
4. Keep commits clean and linear.

By contributing, you agree that your contributions will be licensed under the [MIT License](LICENSE)
and that you will abide by the [Code of Conduct](CODE_OF_CONDUCT.md).
