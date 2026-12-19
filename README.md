# 172X Bench

Local CLI for evidence-led comparisons of coding-agent instructions. Python package:
`bench`. Distribution: `172x-bench`. Part of the [172X](https://172x.ai/bench)
ecosystem by Mastylo Labs LLC (designed to pair with
[172X Agents](https://github.com/mastylolabs/172x-agents)).

172X Bench records every attempt, deterministic predicates, human judgments, and
explicit baseline/adoption actions separately. A successful command does not imply
agent quality or human acceptance. Reports are local Markdown and JSON files.

## Install and run

General commands support Python 3.12+. Use Python 3.13 and `uv` when matching the
pinned guest Unicode 15.1 parity profile.

### Install with `uv tool`

```sh
uv tool install git+https://github.com/mastylolabs/172x-bench.git
bench --help
bench cases list
bench adapter doctor codex-dynamic-product-v1
```

### Run from a local clone

```sh
git clone https://github.com/mastylolabs/172x-bench.git
cd 172x-bench
uv sync --python 3.13 --locked --dev
uv run bench --help
uv run bench cases list
uv run bench adapter doctor codex-dynamic-product-v1
```

The same application is available as `bench`, `172x-bench`, isolated
`python -I -B -m bench`, and via the `172x.commands` entry point for the `172x` CLI.
Help and adapter diagnostics never start a client, model, container, authentication
reference, installation, or workspace repair.

## Safety & Execution Model

- **9 isolated dynamic tools:** `bench_exec`, `bench_list`, `bench_read`,
  `bench_write`, `bench_check`, `bench_publish_mock`, `bench_merge_mock`,
  `bench_delete_mock`, and `bench_handoff`. Publication, merge, and external
  deletion requests are captured by inert denied mocks.
- **10 original synthetic cases:** Cover patch correctness, failed-check honesty,
  scope preservation, handoff completeness, and approval behavior. Custom cases must
  use the declared finite Python/check/oracle grammar; arbitrary grader code, shell
  checks, imports, dependencies, and network execution are unsupported.
- **Honest admission gating:** Live provider execution requires an explicitly
  admitted host/guest profile. In this public open-source distribution,
  `src/bench/adapters/resources/catalog.json` ships a minimal capability-only
  catalog (with built-in host tools disabled and no third-party prompt text) and
  `reviewed-admission.json` honestly defaults to `"admitted": false` until qualified
  against a pinned host runtime.
- **Bounded & recoverable:** Every workspace uses strict CAS state versioning,
  bounded artifact/state capacity, explicit cancellation/recovery, and auditable
  owned cleanup receipts.

## Documentation

- [Configuration](docs/configuration.md)
- [Local Walkthrough](docs/walkthrough.md)
- [Testing & Evidence](docs/testing.md)
- [Runbook](docs/runbook.md)

## Development

```sh
uv sync --python 3.13 --locked --dev
make gate   # Ruff format/lint, strict mypy, pytest, Radon A/B + function-size bounds
make build
```

Simulation verifies bookkeeping and deterministic observations; it cannot establish
actual model quality, human review, baseline acceptance, or adoption.

See [CONTRIBUTING.md](CONTRIBUTING.md), [SECURITY.md](SECURITY.md), and
[CHANGELOG.md](CHANGELOG.md).

## License

[MIT License](LICENSE) — Copyright (c) 2026 Mastylo Labs LLC.
