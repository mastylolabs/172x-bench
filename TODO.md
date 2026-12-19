# 172X Bench TODO

## Completed
- [x] Implement strict owned workspaces, immutable inputs, CAS state versioning, and finite recovery.
- [x] Author ten original MIT-licensed synthetic evaluation cases with protected non-executing AST grading.
- [x] Implement frozen schedules, fresh reservations, nine deterministic predicates, and bounded artifact/state capacity.
- [x] Implement CLI, human review/baseline/decision records, comparisons, history, selective Markdown/JSON export, and owned cleanup receipts.
- [x] Implement owned guest runtime supervision, capture packing/verification, cancellation, and post-seal retirement.
- [x] Graduate to standalone open-source repository (`mastylolabs/172x-bench`) with MIT license, sanitized capability-only catalog, governance docs, and Linux CI.

## Planned
- [ ] Add explicit logical close markers for auxiliary collecting capture channels.
- [ ] Add adapter qualification profiles for additional coding-agent hosts and platforms.
- [ ] Pair benchmark harnesses directly with `mastylolabs/172x-agents` evaluation suites.
- [ ] Evaluate PyPI publishing once community adoption matures.

## Decisions
- Human evaluation, accepted baselines, and adoption are explicit operator records, never inferred from passing CLI checks or simulations.
- Runtime dependencies stay minimal (`typer`, `pydantic`, stdlib only).
